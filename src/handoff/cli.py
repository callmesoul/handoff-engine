"""handoffctl：唯一入口。

prompt / skill 不允许直接拼 git 命令或改任务单 JSON，只能调这里。
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import shutil
import subprocess
import threading
import time
import sys
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from . import acceptance_report, doctor, draft_preflight, executil, ids, notification, schema, state
from . import secrets as _secret_files
from .codex_runner import CodexRunner
from .config import Config, find_root
from .deploy import CommitAncestry, VersionProbe, configured_probe_client, is_full_sha, wait_for_deployment
from .deployment_evidence import (
    PENDING_DEPLOYMENT, delivery_identity, deployment_target, has_deployment_evidence,
    require_snapshot, set_aligned_deployment, unmerged_pr,
)
from .dsh_bridge import DshBridge
from .errors import ConfigError, ConflictError, ExecutionError, HandoffError, SchemaError, TaskNotFound, TransitionError
from .frontend_session import FrontendDispatcher, FrontendSessions, session_executor
from .gitcmd import git, resolve_remote_ref, run
from .sanitize import clean, redact_obj
from .scope import resolve_scope
from .store import Actor, TaskStore
from .timeutil import iso
from .verifier import Verifier, summarize


# ---------------------------------------------------------------------------
# 任务单模板
# ---------------------------------------------------------------------------

EMPTY_RESULT = {
    "branch": None,
    "head_sha": None,
    "pr_url": None,
    "pr_number": None,
    "merge_sha": None,
    "executor": None,
    "executor_session_id": None,
    "codex_run_id": None,
    "codex_cli_version": None,
    "prompt_version": None,
    "diff_summary": None,
    "changed_paths": [],
    "worktree": None,
    "codex_thread_id": None,
    "checks": [],
    "notes": None,
}


def empty_deployment(environment: str | None = None) -> dict:
    return {
        "status": "pending",
        "target_sha": None,
        "observed_sha": None,
        "environment": environment,
        "url": None,
        "updated_at": None,
        "error": None,
    }


def resolve_id_placeholders(task_id: str, task: dict) -> None:
    """任务单落库前的规范化（原地修改）：

    1. 把 `contracts/<id>/` 占位写成真实任务 id 路径。任务 id 在 create/amend
       时才生成，草稿里只能写 `<id>` 占位（见 doc/task-draft.example.json）。
    2. openapi_diff 的 `actual_url` 若指向 OpenAPI 却没带 apikey（裸
       `{base_url}/openapi.json` 会 404，`{base_url}/docs/openapi.json` 会 401），
       改成带 apikey 的 `{base_url}/docs/openapi.json?apikey={env:DOCS_API_KEY}`。
       只规范化这两个精确值，不碰调用方显式写的其它地址或已经带 key 的 URL。
    """
    canonical_openapi = "{base_url}/docs/openapi.json?apikey={env:DOCS_API_KEY}"
    # 这两个地址都需要补 apikey：裸路径 404，docs 路径 401。
    openapi_without_key = ("{base_url}/openapi.json", "{base_url}/docs/openapi.json")

    def fix(value):
        return value.replace("<id>", task_id) if isinstance(value, str) else value

    contract = task.get("contract")
    if isinstance(contract, dict) and isinstance(contract.get("path"), str):
        contract["path"] = fix(contract["path"])
    acceptance = task.get("acceptance") or {}
    for check in acceptance.get("checks") or []:
        if not isinstance(check, dict):
            continue
        if isinstance(check.get("expected_path"), str):
            check["expected_path"] = fix(check["expected_path"])
        if (
            check.get("type") == "openapi_diff"
            and check.get("actual_url") in openapi_without_key
        ):
            check["actual_url"] = canonical_openapi
    repro = task.get("repro") or {}
    for att in repro.get("attachments") or []:
        if isinstance(att, dict) and isinstance(att.get("ref"), str):
            att["ref"] = fix(att["ref"])


def new_task(draft: dict) -> dict:
    stamp = iso()
    task = {
        "schema_version": 1,
        "id": draft["id"],
        "revision": 1,
        "attempt": 0,
        "title": draft["title"],
        "source": draft["source"],
        "target": draft["target"],
        "requirement": draft["requirement"],
        "contract": draft.get("contract"),
        "repro": draft.get("repro"),
        "scope": draft["scope"],
        "acceptance": draft["acceptance"],
        # 交接只覆盖 develop 分支的代码交付，不承担数据库迁移。
        # 任务草案可以不写 migration；缺省视为"不需要迁移"。
        "migration": draft.get("migration") or {
            "required": False,
            "backward_compatible": True,
            "plan": "",
            "rollback": "",
            "manual_approval_required": False,
        },
        "status": "open",
        "claim": None,
        "result": dict(EMPTY_RESULT),
        "deployment": empty_deployment(draft["acceptance"].get("environment")),
        "failure": None,
        "created_at": stamp,
        "updated_at": stamp,
    }
    if draft.get("required_secrets"):
        task["required_secrets"] = draft["required_secrets"]
    if "require_business_evidence" in draft:
        task["require_business_evidence"] = draft["require_business_evidence"]
    return task


def slug_from_remote(url: str) -> str | None:
    """git@host:org/repo.git 与 https://host/org/repo.git 都取出 org/repo。"""
    text = url.strip()
    if not text:
        return None
    # 本地路径 / file:// 没有 org/repo 语义，交给 remote 全等匹配
    if text.startswith("/") or text.startswith("file://") or "\\" in text:
        return None
    if len(text) > 2 and text[1] == ":" and text[2] in ("\\", "/"):
        return None
    if text.startswith("git@") and ":" in text:
        path = text.split(":", 1)[1]
    elif "://" in text:
        path = urlsplit(text).path
    else:
        path = text
    path = path.rstrip("/")
    if path.endswith(".git"):
        path = path[: -4]
    parts = [p for p in path.split("/") if p]
    if len(parts) < 2:
        return None
    return "/".join(parts[-2:])


def detect_source_repo(config: Config, path: str | Path) -> str | None:
    """从 --source-path 的 origin 认仓库。认不出就返回 None，交给草稿。"""
    res = git(path, "remote", "get-url", "origin")
    if not res.ok:
        return None
    remote = res.stdout.strip()
    slug = slug_from_remote(remote)
    if slug and slug in config.repositories:
        return slug

    for repo in config.repositories.values():
        if repo.remote and repo.remote_url.rstrip("/") == remote.rstrip("/"):
            return repo.id

    if slug:
        candidates = ", ".join(sorted(r.id for r in config.repos_by_role("frontend"))) or "（无）"
        raise SchemaError(
            f"--source-path 属于 {slug}，但没在 config/repositories.yaml 注册。"
            f"已注册的前端仓：{candidates}"
        )
    return None


def head_sha(repo_path: str | Path) -> str:
    path = Path(repo_path).expanduser()
    if not path.is_dir():
        raise SchemaError(f"--source-path 不是目录: {path}")
    result = git(path, "rev-parse", "HEAD")
    if not result.ok:
        raise SchemaError(f"无法读取 {path} 的 HEAD（是 git 仓库吗？）: {clean(result.stderr, 300)}")
    return result.stdout.strip()


# ---------------------------------------------------------------------------
# 命令实现
# ---------------------------------------------------------------------------


def _repo_file_bytes(src: Path) -> bytes:
    """读入要存进交接仓的内容。文本文件统一转 LF。

    交接仓 .gitattributes 对 *.md/*.json/*.yaml 强制 eol=lf；若按原始字节复制，
    CRLF 文件记录的 sha256 在 git 提交规范化后会与仓库实际文件不一致。"""
    data = src.read_bytes()
    if b"\x00" not in data:
        try:
            data = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
        except UnicodeDecodeError:
            pass
    return data


def _copy_repo_file(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(_repo_file_bytes(src))


def cmd_create(args, config: Config) -> dict:
    root = config.root
    store = TaskStore(root, config, push=not args.no_push)

    if args.no_session_register:
        raise SchemaError("--no-session-register 已禁用：创建任务必须登记原前端会话")
    detected_executor, detected_session = current_agent_session()
    explicit_thread = (args.source_thread or "").strip()
    thread_id = explicit_thread or detected_session
    if not thread_id:
        raise SchemaError(
            "创建任务必须登记原前端会话：当前环境没有 CODEX_THREAD_ID / DSH_SESSION_ID，"
            "请从 Codex/DSH 会话执行，或显式传 --source-thread"
        )
    workspace = args.source_workspace or args.source_path or str(Path.cwd())
    executor_hint = args.source_executor or (detected_executor if not explicit_thread else None)
    executor = _frontend_executor(executor_hint, thread_id)

    draft_path = Path(args.from_file).expanduser()
    if not draft_path.is_absolute():
        draft_path = Path.cwd() / draft_path
    with open(draft_path, "r", encoding="utf-8") as fh:
        draft = json.load(fh)

    explicit_id = draft.get("id")
    if explicit_id and not ids.is_task_id(explicit_id):
        raise SchemaError(f"任务 ID 格式非法: {explicit_id!r}")

    # 先把本地输入一次查完，别让人改一处跑一次
    problems: list[str] = []

    contract_src: Path | None = None
    if args.contract:
        contract_src = Path(args.contract).expanduser()
        if not contract_src.is_absolute():
            contract_src = Path.cwd() / contract_src
        if not contract_src.is_file():
            problems.append(
                f"契约文件不存在: {contract_src}"
                "（--contract 可省略；仓库自带示例 doc/openapi.example.yaml）"
            )

    attachment_srcs: list[Path] = []
    for item in args.attachment or []:
        src = Path(item).expanduser()
        if not src.is_absolute():
            src = Path.cwd() / src
        if not src.is_file():
            problems.append(f"附件不存在: {src}")
            continue
        attachment_srcs.append(src)

    if args.source_path:
        source_dir = Path(args.source_path).expanduser()
        if not source_dir.is_dir():
            problems.append(f"--source-path 不是目录: {source_dir}")

    if len({src.name for src in attachment_srcs}) != len(attachment_srcs):
        problems.append("附件文件名重复，请重命名后再创建")

    if problems:
        raise SchemaError(f"创建前的输入检查未通过（{len(problems)} 处）", errors=problems)

    if not Path(workspace).expanduser().is_dir():
        raise SchemaError(f"前端工作区不存在: {workspace}")

    # 显式 flag > 从 --source-path 自动识别 > 草稿
    if args.target:
        draft.setdefault("target", {})["repo"] = args.target
    if args.environment:
        draft.setdefault("acceptance", {})["environment"] = args.environment
    if getattr(args, "require_business_evidence", False):
        draft["require_business_evidence"] = True

    if args.source_path:
        draft.setdefault("source", {})
        draft["source"]["commit_sha"] = head_sha(args.source_path)
        detected = detect_source_repo(config, args.source_path)
        chosen = args.source_repo or detected or draft["source"].get("repo")
        if chosen:
            draft["source"]["repo"] = chosen
    if not draft.get("source", {}).get("commit_sha"):
        raise SchemaError("source.commit_sha 缺失：用 --source-path 指定前端仓库，或在草稿里写完整 SHA")

    # 前端无权选择后端基线；兼容旧草稿，但由 worker 认领时重新固定。
    target = draft.get("target") or {}
    target.pop("base_sha", None)

    # 路径知识属于目标仓库。旧草稿中的 raw glob 不再生效，只保留语义边界；
    # 创建时把后端配置的 profile 解析并固化到任务单，后续配置变化不影响该任务。
    target_repo_id = str(target.get("repo") or "")
    target_repo = config.repositories.get(target_repo_id)
    if target_repo is None:
        raise SchemaError(f"目标项目未注册: {target_repo_id!r}")
    draft_scope = draft.get("scope") or {}
    if not isinstance(draft_scope, dict):
        raise SchemaError("scope 必须是对象")
    profile_name = draft.pop("scope_profile", None)
    draft["scope"] = resolve_scope(
        target_repo,
        profile_name=profile_name,
        out_of_scope=draft_scope.get("out_of_scope") or [],
    )

    draft.setdefault("repro", None)
    draft["acceptance"] = acceptance_report.for_new_task(draft.get("acceptance"), draft["source"], target)
    # 证据场景的 expected 必须是实测值能等值比对的标量；叙述句在这里就拦下，
    # 免得发单后每次真实取证都被判「实测值与预期不符」。
    scenario_errors = schema.evidence_scenario_errors(draft["acceptance"], require_owners=True)
    if scenario_errors:
        raise SchemaError("业务证据场景分工或预期值未通过校验", errors=scenario_errors)
    split_exception = draft_preflight.validate_create(
        draft, split_exception_confirmed=getattr(args, "confirm_split_exception", False),
    )
    contract_bytes = _repo_file_bytes(contract_src) if contract_src is not None else None
    attachments = [(src.name, _repo_file_bytes(src)) for src in attachment_srcs]

    def describe(candidate: str, *, preflight: bool) -> tuple[dict, dict[Path, bytes]]:
        # 保留未展开的模板：每次换号都从原始 <id> 生成路径和摘要。
        body = copy.deepcopy(draft)
        body["id"] = candidate
        resolve_id_placeholders(candidate, body)
        materials: dict[Path, bytes] = {}
        if contract_src is not None and contract_bytes is not None:
            dest = store.contract_dir(candidate) / contract_src.name
            materials[dest] = contract_bytes
            body["contract"] = {
                "kind": args.contract_kind,
                "path": dest.relative_to(root).as_posix(),
                "sha256": sha256(contract_bytes).hexdigest(),
            }
        elif (contract := body.get("contract")) and contract.get("path") and not contract.get("sha256"):
            if preflight:
                contract["sha256"] = "0" * 64  # 先校验形状，实际摘要在同步后读取
            elif (path := root / contract["path"]).is_file():
                contract["sha256"] = schema.sha256_file(path)
        if attachments:
            repro = body.get("repro") or {"error": "", "logs": "", "attachments": []}
            for name, data in attachments:
                dest = store.artifact_dir(candidate) / name
                materials[dest] = data
                repro.setdefault("attachments", []).append({
                    "kind": "store_path", "ref": dest.relative_to(root).as_posix(),
                    "sha256": sha256(data).hexdigest(), "repo": None,
                    "commit_sha": None, "path": None,
                })
            body["repro"] = repro
        required = _secret_files.collect_requirements(body, config)
        if required:
            body["required_secrets"] = required
        else:
            body.pop("required_secrets", None)
        return new_task(body), materials

    task_id = explicit_id or store.new_task_id()
    task, _ = describe(task_id, preflight=True)
    schema.validate_task(task)
    local_errors = schema.semantic_errors(task, config, check_files=False)
    if local_errors:
        raise SchemaError("创建前的任务校验未通过", errors=local_errors)

    secret_provision = {"status": "disabled"}
    secret_preflight = {"status": "not_required", "checked": []}

    def prepare_create(prepared: dict, undo: ExitStack) -> list[Path]:
        # 此回调在 store 锁中且撞号检查之后运行；仅写本次提交会暂存的文件。
        described, materials = describe(prepared["id"], preflight=False)
        described["created_at"] = prepared["created_at"]
        described["updated_at"] = prepared["updated_at"]
        prepared.update(described)
        schema.validate_task(prepared)
        for path, data in materials.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                with path.open("xb") as stream:
                    undo.callback(path.unlink, missing_ok=True)
                    stream.write(data)
            except FileExistsError as exc:
                raise ConflictError(f"创建任务不会覆盖已有文件: {path.relative_to(root)}") from exc
        return list(materials)

    dispatcher = FrontendDispatcher(root, config.notifications, codex_binary=config.codex.binary)

    def before_write(prepared: dict) -> Callable[[], None]:
        nonlocal secret_preflight, secret_provision
        candidate = prepared["id"]
        stamp = dispatcher.register(
            candidate, thread_id=thread_id, workspace=workspace,
            executor=executor, create_only=True,
            allow_shared_session=getattr(args, "allow_shared_session", False),
        )

        try:
            required = prepared.get("required_secrets", [])
            if required and (getattr(args, "provision_secrets", False) or config.secrets.provision_push):
                secret_provision = notification.provision_secrets(
                    root, config.notifications, required, task_id=candidate
                )
            secret_preflight = notification.preflight_secrets(
                root, config.notifications, required, task_id=candidate
            )
        except BaseException:
            dispatcher.sessions.rollback_registration(candidate, stamp)
            raise
        return lambda: dispatcher.sessions.rollback_registration(candidate, stamp)

    created = store.create(
        task,
        summary=f"创建任务：{task['title']}",
        prepare=prepare_create,
        before_write=before_write,
        regenerate_id=None if explicit_id else store.new_task_id,
        split_exception=split_exception,
    )
    session_result = {
        "status": "registered",
        "executor": executor,
        "thread_id": thread_id,
        "workspace": str(Path(workspace).expanduser().resolve()),
    }
    notify_result = {"status": "disabled"}
    if config.notifications.url and not args.no_push:
        payload = notification.task_created_payload(
            task_id=created["id"],
            revision=created["revision"],
            store_commit=created.get("_commit") or "",
            reply_url=config.notifications.completion_url,
        )
        notifier = None
        try:
            notifier = notification.Notifier(root, config.notifications)
            event_id = notifier.enqueue(payload)
            notify_result = {
                "status": "pending",
                "delivery": "background_notifier",
                "event_id": event_id,
                "pending": notifier.outbox.pending_count(),
            }
        except HandoffError as exc:
            # 任务已经成功写入交接仓。入队失败不能把已创建说成失败。
            status = notifier.outbox.status(payload["event_id"]) if notifier else None
            notify_result = {
                "status": "pending" if status else "error",
                "event_id": payload["event_id"],
                "error": exc.message,
            }
        except Exception as exc:  # noqa: BLE001 - Git 任务已经创建，通知层不能反向改写事实
            status = notifier.outbox.status(payload["event_id"]) if notifier else None
            notify_result = {
                "status": "pending" if status else "error",
                "event_id": payload["event_id"],
                "error": clean(f"{type(exc).__name__}: {exc}", 500),
            }
    out = {
        "id": created["id"],
        "revision": created["revision"],
        "status": created["status"],
        "store_commit": created.get("_commit"),
        "notification": notify_result,
        "secret_preflight": secret_preflight,
        "secret_provision": secret_provision,
        "frontend_session": session_result,
        "next": f"handoffctl show {created['id']}",
    }
    return out


def cmd_show(args, config: Config) -> dict:
    store = TaskStore(config.root, config, push=False)
    task = store.get(args.task_id)
    if getattr(args, "json", False):
        return task
    return _task_brief(task)


def cmd_report(args, config: Config) -> dict:
    task = TaskStore(config.root, config, push=False).get(args.task_id)
    report = acceptance_report.current_report(task)
    if report is None:
        raise ConflictError(f"{task['id']}: 当前 attempt 尚无共享验收报告")
    return {"id": task["id"], **report}


def submit_frontend_conversation(
    store: TaskStore, task_id: str, *, request_id: str, kind: str, text: str,
) -> dict:
    """Shared CLI/panel entry; change requires explicit configuration and backend approval."""
    from .conversation import ConversationStore

    if kind == "change" and getattr(store.config.panel, "conversation_changes", False) is not True:
        raise SchemaError("尚未启用 change；只支持 question，除非配置 panel.conversation_changes: true")
    return ConversationStore(store).submit(task_id, request_id=request_id, kind=kind, text=text)


def cmd_conversation(args, config: Config) -> dict:
    from .conversation import MAX_TEXT_BYTES, ConversationStore, public_message

    task_id = args.task_id
    if not ids.is_task_id(task_id):
        raise SchemaError("任务 ID 格式非法")
    if args.from_file is None:
        if args.request_id is not None or args.kind is not None:
            raise SchemaError("--request-id 和 --kind 只能与 --from-file 一起使用")
        if args.message is not None and not ids.is_ulid(args.message):
            raise SchemaError("--message 必须是消息 ULID")
        store = TaskStore(config.root, config, push=False)
        records = ConversationStore(store).list(task_id)
        if args.message is not None:
            for record in records:
                if record["id"] == args.message:
                    return {"task_id": task_id, "message": public_message(record)}
            raise TaskNotFound("该交接任务没有此协作消息", task_id=task_id, message_id=args.message)
        return {"task_id": task_id, "count": len(records), "messages": [public_message(r) for r in records]}

    if not args.request_id:
        raise SchemaError("发送协作消息必须提供 --request-id；重试需复用同一 ID")
    store = TaskStore(config.root, config)
    task = ConversationStore(store).task_snapshot(task_id, sync=True)
    source_repo = task["source"]["repo"]
    repo = config.repositories.get(source_repo)
    if repo is None or repo.role != "frontend" or detect_source_repo(config, Path.cwd()) != source_repo:
        raise SchemaError("请在任务的原前端来源仓库中发送协作消息")
    binding = FrontendSessions(config.notifications.session_path(config.root)).session(task_id)
    if binding is None:
        raise SchemaError("本机尚未登记该任务的原前端会话，不能发送协作消息")
    executor, thread_id = current_agent_session()
    if thread_id and (binding["thread_id"] != thread_id or session_executor(binding) != executor):
        raise SchemaError("仅该任务登记的原前端会话可以发送协作消息")
    try:
        with Path(args.from_file).expanduser().open("rb") as fh:
            raw = fh.read(MAX_TEXT_BYTES + 1)
        if len(raw) > MAX_TEXT_BYTES:
            raise SchemaError(f"协作消息不得超过 {MAX_TEXT_BYTES} 字节")
        text = raw.decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise SchemaError("无法读取协作消息文件，请提供 UTF-8 文本") from exc
    record = submit_frontend_conversation(
        store, task_id, request_id=args.request_id, kind=args.kind or "question", text=text,
    )
    return {"task_id": task_id, "message": public_message(record)}


def cmd_agent_question(args, config: Config) -> dict:
    from .agent_questions import AgentQuestionsStore

    task_id, question_id = args.task_id, args.question_id
    if not ids.is_task_id(task_id) or not ids.is_ulid(question_id):
        raise SchemaError("任务或问题 ID 格式非法")
    write = args.answer_stdin or args.human
    store = TaskStore(config.root, config, push=write)
    questions = AgentQuestionsStore(store)
    if not write:
        return {"question": questions.get(task_id, question_id, sync=True)}

    store.sync()
    task = questions.task_at(task_id, store._tree_head())
    source_repo = task["source"]["repo"]
    repo = config.repositories.get(source_repo)
    if repo is None or repo.role != "frontend" or detect_source_repo(config, Path.cwd()) != source_repo:
        raise SchemaError("请从任务的原前端工作区答复；也可以在前端任务面板手工回答")
    sessions = FrontendSessions(config.notifications.session_path(config.root))
    executor, thread_id = current_agent_session()

    def check_binding():
        return sessions.guard_original_question_session(task_id, executor=executor, thread_id=thread_id)

    if args.human:
        return {"question": questions.require_human(task_id, question_id, commit_guard=check_binding)}

    # Do not hold the registry lock while waiting for input. Authorization is
    # checked again in the publication transaction, after stdin and Git sync.
    with check_binding():
        pass

    limit = 1024 * 1024
    raw = sys.stdin.buffer.read(limit + 1)
    if len(raw) > limit:
        raise SchemaError("结构化回答不能超过 1 MiB")
    try:
        answers = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise SchemaError("请通过标准输入提供 UTF-8 的 JSON 回答数组") from exc
    result = questions.answer(
        task_id, question_id, f"agent:{question_id}", answers, source="agent", commit_guard=check_binding,
    )
    return {"question": result}


def cmd_submit_evidence(args, config: Config) -> dict:
    """补交本轮某个执行方的证据；不是验收通过，也不改变任务状态。"""
    store = TaskStore(config.root, config, push=not args.no_push)
    task = store.get(args.task_id)
    if task.get("require_business_evidence") is not True or task["status"] != "deployed":
        raise ConflictError("只可为已部署且要求业务证据的任务补交证据")
    if args.attempt < 1 or args.attempt != task["attempt"]:
        raise ConflictError(f"证据必须属于当前已认领轮次（当前 attempt={task['attempt']}）")
    assigned = acceptance_report.has_assigned_scenarios(task)
    role = getattr(args, "role", None)
    if assigned:
        if role not in ("backend", "frontend"):
            raise SchemaError("按场景分工的任务必须显式指定 --role backend 或 --role frontend")
    else:
        if role not in (None, "backend"):
            raise SchemaError("这个历史任务没有声明场景执行方；补证命令不支持 --role frontend")
        role = "backend"
    try:
        with Path(args.from_file).expanduser().open(encoding="utf-8") as fh:
            raw = fh.read(acceptance_report.MAX_LENGTH + 1)
    except (OSError, UnicodeError) as exc:
        raise SchemaError("无法读取证据文件，请提供 UTF-8 文本") from exc
    report = (
        acceptance_report.from_role_submission(task, raw, config, role=role)
        if assigned else acceptance_report.from_submission(task, raw, config)
    )
    def apply(current: dict) -> None:
        require_snapshot(current, task)
        current["result"]["report"] = report
        current["result"].pop("verification_outcome", None)

    observed = (task.get("deployment") or {}).get("observed_sha")
    written = store.update(
        task["id"], expected_revision=task["revision"], mutate=apply,
        event_type="verification.evidence_submitted", summary=f"{role} 补交本轮业务证据",
        actor=Actor("user", args.actor or "cli"),
        metadata={"report_source": report["source"], "role": role},
    )
    response = {
        "id": written["id"], "status": written["status"], "attempt": written["attempt"],
        "revision": written["revision"], "message": "已保存本轮证据，请重新运行 deliver 验收",
    }
    # Only newly available backend facts (or a later deliver) should wake the
    # frontend. Do not require a prior deliver to still be marked awaiting: a
    # partial frontend submission clears that marker, while a backend submission
    # that unlocks a dependency must still wake the original session.
    if role == "backend":
        request = _request_frontend_evidence(
            store, config, written, observed=observed, allowed=True,
        )
        if request is not None:
            response["frontend_evidence_request"] = request
    if assigned and report.get("contributions"):
        response["evidence_roles"] = sorted(report["contributions"])
    return response


def _request_frontend_evidence(
    store: TaskStore,
    config: Config,
    task: dict,
    *,
    observed: str | None,
    allowed: bool,
) -> dict | None:
    """通知原先的前端会话补做已就绪的场景；不改变任务状态或验收结论。"""
    if not allowed or task.get("status") != "deployed" or not acceptance_report.has_assigned_scenarios(task):
        return None
    if not isinstance(observed, str) or not is_full_sha(observed):
        return None
    pending = acceptance_report.pending_frontend_scenario_ids(task, observed)
    if not pending:
        return None
    commit = task.get("_commit") or store.task_commit(task["id"])
    return notification.emit_frontend_evidence_requested(
        store.root, config.notifications, task, commit, pending,
    )


def _task_brief(task: dict) -> dict:
    brief = {
        "id": task["id"],
        "title": task["title"],
        "status": task["status"],
        "revision": task["revision"],
        "attempt": task["attempt"],
        "target": f"{task['target']['repo']}@{task['target']['base_ref']}",
        "worker": (task.get("claim") or {}).get("worker_id"),
        "lease_expires_at": (task.get("claim") or {}).get("lease_expires_at"),
        "branch": task["result"].get("branch"),
        "head_sha": task["result"].get("head_sha"),
        "pr": task["result"].get("pr_url"),
        "merge_sha": task["result"].get("merge_sha"),
        "deployment": task["deployment"].get("status"),
        "observed_sha": task["deployment"].get("observed_sha"),
        "failure": task["failure"],
        "updated_at": task["updated_at"],
    }
    if task.get("require_business_evidence") is True:
        brief["require_business_evidence"] = True
        if task["status"] == "deployed" and task["result"].get("verification_outcome") == acceptance_report.AWAITING_BUSINESS_EVIDENCE:
            brief.update(verification_outcome=acceptance_report.AWAITING_BUSINESS_EVIDENCE,
                         message=acceptance_report.AWAITING_MESSAGE,
                         evidence_gap=acceptance_report.missing_evidence_reason(task))
    return brief


def cmd_list(args, config: Config) -> dict:
    store = TaskStore(config.root, config, push=False)
    tasks = store.list_tasks(status=args.status)
    return {"count": len(tasks), "tasks": [_task_brief(t) for t in tasks]}


def cmd_delete(args, config: Config) -> dict:
    if not args.yes:
        raise SchemaError("删除任务是不可逆工作区操作；确认范围后重新执行并加 --yes")
    if args.all and args.task_ids:
        raise SchemaError("--all 不能和任务 ID 同时使用")
    if not args.all and not args.task_ids:
        raise SchemaError("请指定至少一个任务 ID，或使用 --all")

    store = TaskStore(config.root, config, push=not args.no_push)
    result = store.delete_tasks(args.task_ids, delete_all=args.all)
    outbox = notification.Outbox(config.notifications.outbox_path(config.root))
    result["notifications_deleted"] = outbox.delete_tasks(result["deleted"])
    sessions = FrontendSessions(config.notifications.session_path(config.root))
    result["frontend_sessions_deleted"] = sessions.delete_tasks(result["deleted"])

    # 管理索引是派生数据；只在本机已有索引时增量应用删除提交。
    index_path = config.admin.database_path(config.root)
    if index_path.is_file():
        from .admin.indexer import Indexer

        stats = Indexer(config).index_incremental()
        result["index_head"] = stats["head"]
    return result


def cmd_validate(args, config: Config) -> dict:
    store = TaskStore(config.root, config, push=False)
    tasks = store.list_tasks()
    bad = []
    for task in tasks:
        errs = schema.errors_for("task", task)
        errs.extend(schema.semantic_errors(task, config, config.root))
        if errs:
            bad.append({"id": task.get("id"), "errors": errs})
    return {"checked": len(tasks), "invalid": len(bad), "problems": bad}


def cmd_transition(args, config: Config) -> dict:
    store = TaskStore(config.root, config, push=not args.no_push)
    task = store.get(args.task_id)
    expected = args.expected_revision if args.expected_revision is not None else task["revision"]
    reason = (args.reason or "").strip()
    actor = Actor("user", args.actor or "cli")

    if args.to == "failed":
        # 人工验收发现交付不可用时，这是唯一的正式出口。
        # 任务单校验要求「状态 failed 必须记录失败阶段与原因」（schema.py），
        # 所以必须走 store.fail 写入结构化 failure；只改 status 会被拒绝。
        # 有了 failure.stage=verification，amend / reverify / 重新入队才可用；
        # 缺了它，任务只能永久停在 deployed，验收标准写错了也改不了。
        if not reason:
            raise SchemaError("--to failed 必须提供 --reason，它会写入 failure.message")
        return _task_brief(
            store.fail(
                args.task_id,
                stage=args.failure_stage,
                message=reason,
                observed_sha=(task.get("deployment") or {}).get("observed_sha"),
                expected_revision=expected,
                actor=actor,
            )
        )

    updated = store.transition(
        args.task_id,
        args.to,
        expected_revision=expected,
        summary=reason or f"手动转为 {args.to}",
        actor=actor,
    )
    return _task_brief(updated)


def cmd_record_result(args, config: Config) -> dict:
    """回填目录模式下人工提交后的交付结果（head_sha / branch）。

    为什么需要这条命令：目录模式（`work_dir`）默认不提交、不推送，改动留在用户
    自己的工作副本里，由人 review 后自行提交。但 `result.head_sha` 是后续所有
    环节的前置条件——`cmd_deliver` 要拿它对部署版本，「恢复推进」也要它才肯往下
    走（没有就报「任务缺少 merge_sha/head_sha，无法对齐部署」）。人提交完却没有
    受支持的入口把 sha 写回任务单，任务就永久卡在 delivered。

    这条命令就是那个入口：只写 result 里的交付事实，不动 requirement /
    acceptance / 状态；状态推进仍然由 transition / deliver / advance 决定。
    """
    store = TaskStore(config.root, config, push=not args.no_push)
    task = store.get(args.task_id)
    expected = args.expected_revision if args.expected_revision is not None else task["revision"]

    head_sha = (args.head_sha or "").strip()
    if head_sha and (len(head_sha) != 40 or any(c not in "0123456789abcdef" for c in head_sha.lower())):
        raise SchemaError(f"--head-sha 必须是 40 位十六进制提交，得到 {head_sha!r}")
    pr_url = (getattr(args, "pr", None) or "").strip()
    pr_number = None
    if pr_url:
        match = re.search(r"/pull/(\d+)", pr_url)
        if not match:
            raise SchemaError(f"--pr 必须是 PR 链接（形如 https://github.com/o/r/pull/58），得到 {pr_url!r}")
        pr_number = int(match.group(1))
    if not head_sha and not args.branch and not pr_url:
        raise SchemaError("至少要给 --head-sha、--branch 或 --pr")

    status = task["status"]
    allowed = ("delivered", "awaiting_merge", "merged", "deployed", "verifying", "failed")
    if status not in allowed:
        raise SchemaError(
            f"状态 {status} 不接受交付结果回填（仅 {', '.join(allowed)}）", errors=[f"当前状态: {status}"]
        )

    def mutate(t: dict) -> None:
        result = t.setdefault("result", dict(EMPTY_RESULT))
        if head_sha:
            result["head_sha"] = head_sha
        if args.branch:
            result["branch"] = args.branch.strip()
        if pr_url:
            # pr_number 是「恢复推进」判断走合并还是目录模式的唯一依据，
            # 只写 pr_url 不写它等于没写。
            result["pr_url"] = pr_url
            result["pr_number"] = pr_number
        notes = clean(args.note or "", 3600)
        if notes:
            result["notes"] = notes
        elif not result.get("notes"):
            result["notes"] = "目录模式：人工提交后回填交付结果"

    updated = store.update(
        args.task_id,
        expected_revision=expected,
        mutate=mutate,
        # 复用既有的审计修正类型：这就是「人把任务单里缺的事实补上」，
        # 没必要为它新增一个 schema 枚举值去扩大契约面。
        event_type="audit.correction_recorded",
        summary=args.reason
        or (
            f"回填交付结果：head_sha={head_sha[:12] or '-'} "
            f"branch={args.branch or '-'} pr={pr_number or '-'}"
        ),
        actor=Actor("user", args.actor or "cli"),
        metadata={"head_sha": head_sha, "branch": args.branch, "pr_url": pr_url},
    )
    return {
        "id": updated["id"],
        "status": updated["status"],
        "revision": updated["revision"],
        "result": {
            "branch": (updated.get("result") or {}).get("branch"),
            "head_sha": (updated.get("result") or {}).get("head_sha"),
            "pr_url": (updated.get("result") or {}).get("pr_url"),
            "pr_number": (updated.get("result") or {}).get("pr_number"),
        },
    }


def cmd_amend(args, config: Config) -> dict:
    """受控修订失败任务的 requirement、acceptance 与附带契约。"""
    store = TaskStore(config.root, config, push=not args.no_push)
    amendment_path = Path(args.from_file).expanduser().resolve()
    if not amendment_path.is_file():
        raise SchemaError(f"修订文件不存在: {amendment_path}")
    with open(amendment_path, "r", encoding="utf-8") as fh:
        amendment = json.load(fh)
    allowed = {"acceptance", "requirement_replacements", "required_secrets"}
    extras = sorted(set(amendment) - allowed)
    if extras:
        raise SchemaError("修订文件包含未允许字段", errors=extras)
    if "acceptance" not in amendment:
        raise SchemaError("修订文件必须包含 acceptance")
    scenario_errors = schema.evidence_scenario_errors(amendment["acceptance"], require_owners=True)
    if scenario_errors:
        raise SchemaError("业务证据场景分工或预期值未通过校验", errors=scenario_errors)
    replacements = amendment.get("requirement_replacements") or []
    if not isinstance(replacements, list):
        raise SchemaError("requirement_replacements 必须是数组")

    contract_src = Path(args.contract).expanduser().resolve() if args.contract else None
    if contract_src is not None and not contract_src.is_file():
        raise SchemaError(f"契约文件不存在: {contract_src}")

    current = store.get(args.task_id)
    expected = args.expected_revision if args.expected_revision is not None else current["revision"]
    if current["revision"] != expected:
        raise ConflictError(
            f"{args.task_id}: revision 冲突（本地期望 {expected}，仓库实际 {current['revision']}）",
            expected=expected,
            actual=current["revision"],
        )

    def apply_content(task: dict) -> None:
        failure = task.get("failure") or {}
        # 两个入口：verification 失败（原有行为），以及尚未通过验收的 deployed。
        # 后者存在的原因：验收标准本身写错时（例如只验了鉴权和 OpenAPI，从没触达业务路径），
        # 不该先伪造一次失败才有资格修契约。修订后走 reverify，保留 merge SHA 与 attempt，
        # 不重新运行实现。failed 且非 verification 的任务仍然拒绝。
        if failure.get("stage") != "verification" and task.get("status") != "deployed":
            raise SchemaError("只有 verification 失败或尚未通过验收（deployed）的任务允许修订验收契约")
        requirement = task["requirement"]
        for idx, replacement in enumerate(replacements):
            if not isinstance(replacement, dict) or set(replacement) != {"old", "new"}:
                raise SchemaError(f"requirement_replacements[{idx}] 必须且只能包含 old/new")
            old = replacement["old"]
            new = replacement["new"]
            if not isinstance(old, str) or not old or not isinstance(new, str) or not new:
                raise SchemaError(f"requirement_replacements[{idx}] 的 old/new 必须是非空字符串")
            if requirement.count(old) != 1:
                raise SchemaError(f"requirement_replacements[{idx}].old 必须在 requirement 中恰好出现一次")
            requirement = requirement.replace(old, new, 1)
        task["requirement"] = requirement
        previous_requirements = task.pop("required_secrets", []) or []
        revised_acceptance = amendment["acceptance"]
        if not isinstance(revised_acceptance, dict):
            raise SchemaError("acceptance 必须是对象")
        task["acceptance"] = dict(revised_acceptance)
        previous_report = current["acceptance"].get("report")
        if "report" in revised_acceptance and revised_acceptance["report"] != previous_report:
            raise SchemaError("amend 不会重新执行后端；不能新增或修改共享报告要求")
        if previous_report is not None:
            task["acceptance"]["report"] = previous_report
        # 修订文件同样可能是草稿占位（contracts/<id>/...），落库前换真实路径。
        resolve_id_placeholders(task["id"], task)
        # 清理早期 worker 写入、但当前 schema 已由标准字段替代的别名。
        task["result"].pop("executor", None)
        task["result"].pop("executor_session_id", None)
        if contract_src is not None:
            dest = store.contract_dir(task["id"]) / contract_src.name
            _copy_repo_file(contract_src, dest)
            task["contract"] = {
                "kind": (task.get("contract") or {}).get("kind", "text"),
                "path": str(dest.relative_to(config.root)).replace(os.sep, "/"),
                "sha256": schema.sha256_file(dest),
            }
        placeholder_names, _registered = _secret_files.requirement_usage(task, config)
        if "required_secrets" in amendment:
            explicit_requirements = amendment.get("required_secrets") or []
        else:
            # 仅保留新 acceptance 仍使用的显式 placeholder 绑定；registered requirements
            # 必须按当前 checks.yaml 从零物化，不能把旧 suite 的需求带进新修订。
            explicit_requirements = [
                item for item in previous_requirements
                if isinstance(item, dict) and item.get("env") in placeholder_names
            ]
        if explicit_requirements:
            task["required_secrets"] = explicit_requirements
        required_secrets = _secret_files.collect_requirements(task, config)
        if required_secrets:
            task["required_secrets"] = required_secrets
        else:
            task.pop("required_secrets", None)

    # 先构造完整候选。新契约暂存到最终路径并保留旧内容；任何校验、预检或
    # store 更新失败都会原样回滚，避免失败修订遗留/覆盖契约文件。
    candidate = copy.deepcopy(current)
    apply_content(candidate)
    contract_dest: Path | None = None
    contract_backup: bytes | None = None
    contract_existed = False
    if contract_src is not None:
        contract_dest = store.contract_dir(candidate["id"]) / contract_src.name
        contract_existed = contract_dest.is_file()
        if contract_existed:
            contract_backup = contract_dest.read_bytes()
        contract_dest.parent.mkdir(parents=True, exist_ok=True)
        if contract_src.resolve() != contract_dest.resolve():
            staging = contract_dest.with_name(f".{contract_dest.name}.{ids.ulid()}.tmp")
            try:
                shutil.copyfile(contract_src, staging)
                os.replace(staging, contract_dest)
            finally:
                if staging.exists():
                    staging.unlink()
        candidate["contract"] = {
            "kind": (candidate.get("contract") or {}).get("kind", "text"),
            "path": str(contract_dest.relative_to(config.root)).replace(os.sep, "/"),
            "sha256": schema.sha256_file(contract_dest),
        }

    try:
        schema.validate_task_full(candidate, config, config.root)
        secret_preflight = notification.preflight_secrets(
            config.root,
            config.notifications,
            candidate.get("required_secrets") or [],
            task_id=candidate["id"],
        )

        def mutate(task: dict) -> None:
            apply_content(task)
            # 清理早期 worker 写入、但当前 schema 已由标准字段替代的别名。
            task["result"].pop("executor", None)
            task["result"].pop("executor_session_id", None)
            if contract_dest is not None:
                task["contract"] = copy.deepcopy(candidate["contract"])

        updated = store.update(
            args.task_id,
            expected_revision=expected,
            mutate=mutate,
            event_type="task.acceptance_amended",
            summary=f"修订验收契约：{args.reason}",
            actor=Actor("user", args.actor or "cli"),
            metadata={"reason": args.reason},
        )
    except Exception:
        if contract_dest is not None:
            if contract_existed and contract_backup is not None:
                contract_dest.write_bytes(contract_backup)
            elif contract_dest.exists():
                contract_dest.unlink()
        raise
    return {
        **_task_brief(updated),
        "contract": updated.get("contract"),
        "checks": [check["id"] for check in updated["acceptance"]["checks"]],
        "secret_preflight": secret_preflight,
    }


def cmd_reverify(args, config: Config) -> dict:
    store = TaskStore(config.root, config, push=not args.no_push)
    task = store.get(args.task_id)
    expected = args.expected_revision if args.expected_revision is not None else task["revision"]
    if task["revision"] != expected:
        raise ConflictError(
            f"{args.task_id}: revision 冲突（本地期望 {expected}，仓库实际 {task['revision']}）",
            expected=expected,
            actual=task["revision"],
        )
    # 所有本地 state/schema 检查先于远端密钥查询，避免非法操作形成 presence oracle。
    state.assert_reverify_transition(task, args.task_id)
    if not task.get("deployment", {}).get("target_sha") or not task["deployment"].get("observed_sha"):
        raise SchemaError(f"{args.task_id}: 缺少 target_sha/observed_sha，不能重新验收")
    candidate = copy.deepcopy(task)
    previous_requirements = candidate.pop("required_secrets", []) or []
    placeholder_names, _registered = _secret_files.requirement_usage(candidate, config)
    retained_bindings = [
        item for item in previous_requirements
        if isinstance(item, dict) and item.get("env") in placeholder_names
    ]
    if retained_bindings:
        candidate["required_secrets"] = retained_bindings
    requirements = _secret_files.collect_requirements(candidate, config)
    if requirements:
        candidate["required_secrets"] = requirements
    else:
        candidate.pop("required_secrets", None)
    schema.validate_task_full(candidate, config, config.root)
    secret_preflight = notification.preflight_secrets(
        config.root, config.notifications, requirements, task_id=task["id"]
    )
    updated = store.request_reverify(
        args.task_id,
        expected_revision=expected,
        reason=args.reason,
        actor=Actor("user", args.actor or "cli"),
        required_secrets=requirements,
    )
    return {**_task_brief(updated), "secret_preflight": secret_preflight}


def cmd_accept(args, config: Config) -> dict:
    """前端验收成功：verified → frontend_accepted（终态记录，不重发完成通知）。"""
    store = TaskStore(config.root, config, push=not args.no_push)
    task = store.get(args.task_id)
    expected = args.expected_revision if args.expected_revision is not None else task["revision"]
    updated = store.transition(
        args.task_id,
        "frontend_accepted",
        expected_revision=expected,
        summary=args.reason or "前端验收通过",
        actor=Actor("user", args.actor or "cli"),
        event_type="frontend.accepted",
    )
    return _task_brief(updated)


def cmd_unaccept(args, config: Config) -> dict:
    """撤回机器自动签署的前端验收：frontend_accepted → verified（仅限自动验收）。"""
    store = TaskStore(config.root, config, push=not args.no_push)
    task = store.get(args.task_id)
    expected = args.expected_revision if args.expected_revision is not None else task["revision"]
    updated = store.revert_auto_frontend_acceptance(
        args.task_id,
        expected_revision=expected,
        reason=args.reason or "撤回自动验收：恢复到 verified",
        actor=Actor("user", args.actor or "cli"),
    )
    return _task_brief(updated)


def cmd_claim(args, config: Config) -> dict:
    store = TaskStore(config.root, config, push=not args.no_push)
    task = store.get(args.task_id)
    target = task["target"]
    base_sha = target.get("base_sha")
    if not base_sha:
        base_sha = resolve_remote_ref(config.repo(target["repo"]), target["base_ref"])
    updated = store.claim(
        args.task_id,
        worker_id=args.worker,
        lease_seconds=args.lease_seconds,
        actor=Actor("worker", args.worker),
        base_sha=base_sha,
    )
    return {"id": updated["id"], "attempt": updated["attempt"], "revision": updated["revision"], "previous": task["status"]}


def cmd_release(args, config: Config) -> dict:
    store = TaskStore(config.root, config, push=not args.no_push)
    updated = store.release_lease(
        args.task_id,
        actor=Actor("user", args.actor or "cli"),
        reason=args.reason,
    )
    return _task_brief(updated)


def cmd_expire(args, config: Config) -> dict:
    store = TaskStore(config.root, config, push=not args.no_push)
    return {"expired": store.expire_stale(actor=Actor("user", args.actor or "cli"))}


def _auto_report_body(task: dict, checks: list[dict], observed_sha: str | None,
                      target_sha: str | None) -> str:
    """执行器本轮没有结构化报告时，按本次验收的真实观察生成一份报告正文。

    只写可观察事实（任务/版本/检查/契约），并明确标注哪些要求未被自动验证——
    绝不编造沙盒测试、账本断言或 OpenAPI 字段比对结果。
    """
    lines = [
        f"# 共享验收报告（attempt {task.get('attempt')}，验收流程自动生成）",
        "",
        "## 说明",
        "执行器本轮未提交结构化 report 字段；本报告由验收流程基于本次验收的真实观察自动生成，"
        "不替代后端证据，也不把版本对齐等同于业务验收通过。",
        "",
        "## 任务与版本",
        f"- 任务：{task.get('id')}",
        f"- 目标：{task['target']['repo']}@{task['target']['base_ref']}，基线 {task['target']['base_sha']}",
        f"- 环境：{task['acceptance']['environment']}",
        f"- 验收目标 SHA：{target_sha}",
        f"- 观测 SHA：{observed_sha}",
        "",
        "## 验收检查（result.checks）",
    ]
    if checks:
        for c in checks:
            lines.append(f"- {c.get('id')}：{c.get('status')}（severity={c.get('severity')}）"
                         f" observed_sha={c.get('observed_sha')}")
            output = clean(str(c.get("output") or ""), 600).replace("\n", " ")
            if output:
                lines.append(f"    - {output}")
    else:
        lines.append("- （无检查项）")
    contract = task.get("contract") or {}
    if contract.get("path"):
        lines.extend([
            "",
            "## 契约附件",
            f"- 路径：{contract['path']}",
            f"- sha256：{contract.get('sha256')}",
        ])
    lines.extend([
        "",
        "## 未验证项",
        "本摘要只记录上方列出的自动检查结果；未被检查覆盖的业务场景，"
        "需要交付方补交证据或人工核实。",
        "",
        "## 结论",
        "以本任务 result.checks 与 failure 字段为准；/version 通过仅证明版本对齐。",
    ])
    return clean("\n".join(lines), 12000)


def _record_verification_report(store, task: dict, outcome: str,
                                observed_sha: str | None, check_summary: str) -> None:
    """验收时把「本轮共享验收报告 + 验收结论」写成一条审计事件。

    只引用写入该验收结论时使用的报告；若任务已更新，不在新快照上补写旧结论。
    """
    report = acceptance_report.current_report(task)
    if not isinstance(report, dict) or not isinstance(report.get("body"), str):
        return
    metadata = redact_obj({
        "kind": "acceptance_report",
        "report_attempt": report.get("attempt"),
        "report_source": report.get("source"),
        "report_body": report["body"],
        "outcome": outcome,
        "observed_sha": observed_sha,
        "check_summary": check_summary,
    })
    # metadata.kind 标记这是报告引用审计，不是主验收事件。
    store.record_observation(
        task["id"],
        event_type="verification.completed",
        summary=f"验收引用本轮共享报告（attempt {report.get('attempt')}）：{outcome}",
        actor=Actor("user", "deliver"),
        metadata=metadata,
        current=lambda t: t["revision"] == task["revision"],
    )


def cmd_deliver(args, config: Config) -> dict:
    root = config.root
    store = TaskStore(root, config, push=not args.no_push)
    task = store.get(args.task_id)
    task_id = task["id"]

    force = bool(getattr(args, "force", False))
    if force and task["status"] == "cancelled":
        raise TransitionError(f"{task_id}: 已取消的任务无法直接进入验收")
    if force and task.get("require_business_evidence") is True and task["attempt"] < 1:
        # Without an attempt, a forced deployed task could never receive evidence.
        raise ConflictError("要求业务证据的任务必须先由交付方认领，才能开始验收")
    if not force and task["status"] not in PENDING_DEPLOYMENT | {"deployed", "verifying", "verified"}:
        return {
            "id": task_id,
            "result": "not_ready",
            "status": task["status"],
            "message": "还没交付到可验收状态，等状态到 delivered/merged/deployed 再跑",
        }
    # 强制验收一个「已 failed 且交付已部署」的任务：先把状态归一到 deployed，
    # 否则下面写结论时 failed→failed 会撞「状态没有变化」，面板只看到一句天书。
    # 复用 request_reverify 的窄入口——它只允许 failed(verification) 或交付已
    # 部署对齐的任务回到 deployed，不会让实现失败借此绕过 worker。
    if force and task["status"] == "failed":
        try:
            state.assert_reverify_transition(task, task_id)
        except TransitionError:
            pass  # 不满足重新验收条件：保持原状，让后续逻辑给出准确拒绝原因。
        else:
            task = store.request_reverify(
                task_id,
                expected_revision=task["revision"],
                reason=getattr(args, "reason", None) or "强制验收：重新验收已部署任务",
                actor=Actor("user", getattr(args, "actor", None) or "cli"),
            )
            _log(f"{task_id}: 强制验收已将 failed 任务归一到 deployed（重新验收）")
    if not force and unmerged_pr(task):
        return {
            "id": task_id,
            "result": "not_ready",
            "status": task["status"],
            "message": "任务有 PR 尚未合并，先走合并流程（面板「恢复推进」会自动处理）",
        }

    deliverable = deployment_target(task)
    # 强制验收（面板「直接进入验收」）：没有可对齐的提交（既无 PR 也无
    # merge_sha/head_sha）时，把「当前环境实际部署的 SHA」当作目标，直接对当前
    # 环境跑验收检查。检查结论如实写入，不会因为没有目标就伪造通过；普通
    # deliver 不受影响，仍按下面的目标对齐逻辑走。
    force_no_target = force and not is_full_sha(deliverable)

    env_name = task["acceptance"]["environment"]
    env = config.env(env_name)
    probe = VersionProbe(configured_probe_client(config))
    target_sha = deployment_target(task)
    if not is_full_sha(target_sha) and not force_no_target:
        raise HandoffError("任务缺少 merge_sha/head_sha，无法对齐部署")
    ancestry = None
    evidence_check: dict | None = None
    evidence_checks: dict[tuple[str, str], dict] = {}

    def contains(target: str, observed: str) -> tuple[bool, str | None]:
        nonlocal ancestry, evidence_check
        if target == observed:
            return True, None
        if force_no_target and observed == seeded_sha:
            # 强制验收以探测到的环境当前 SHA 为目标，它就是本次对齐的权威证据。
            return True, None
        # 等部署期间，后端可能刚推送证据；同步后只查同一份交付的数据。
        current = store.get(task_id)
        if delivery_identity(current) != delivery_identity(task) or unmerged_pr(current):
            raise ConflictError(f"{task_id}: 等待部署期间交付目标已更新，请重试")
        if has_deployment_evidence(store, current, env, observed):
            return True, None
        if ancestry is None:
            ancestry = CommitAncestry(root, config.repo(task["target"]["repo"]))
        local_contains, local_error = ancestry.contains(target, observed)
        if local_contains or not local_error:
            # 本机提交图能正常读取时，正面和明确的负面结论都不必打扰后端。
            return local_contains, None
        # 本机读不到提交图（典型是前端没有目标仓库的私网凭据），请真正运行
        # 后端 worker/panel 的进程用它可以读取的图判断，而不是反复读同一个坏 clone。
        key = (target, observed)
        if key not in evidence_checks:
            evidence_checks[key] = notification.request_deployment_check(
                root, config.notifications,
                task_id=task_id, target_sha=target, observed_sha=observed,
            )
        remote = evidence_checks[key]
        evidence_check = remote
        status = remote.get("status")
        if status == "included":
            # 发布成功不等于前端已经看见：重新同步共享 store，并按与定时重验
            # 相同的证明字段、worker actor 和目标身份复验。
            current = store.get(task_id)
            if delivery_identity(current) != delivery_identity(task) or unmerged_pr(current):
                raise ConflictError(f"{task_id}: 后端核验期间交付目标已更新，请重试")
            if has_deployment_evidence(store, current, env, observed):
                return True, None
            remote_reason = remote.get("reason") or "后端工作区尚未同步到这次发布的证明"
            return False, f"后端已确认提交包含关系，但前端共享库还没有部署证明（{clean(str(remote_reason), 500)}）；本机只读检查：{clean(local_error, 500)}"
        if status == "not_included":
            # 后端已读到权威提交图，明确不包含就是负面结论，而不是「读不到」。
            return False, None
        remote_reason = remote.get("reason") or f"按需检查返回 {status}"
        return False, f"后端按需检查未完成（{status}）：{clean(str(remote_reason), 500)}；本机只读检查：{clean(local_error, 500)}"

    seeded_sha = None
    if force_no_target:
        # 先探测当前环境实际在跑的提交。它就是这轮验收的对齐目标：
        # 「验的就是现在线上这份」。读不到版本接口就没法给出可信结论，如实报
        # 环境异常，而不是伪造一个 SHA 硬写到任务单里。
        observed, probe_error = probe.fetch(env)
        if not is_full_sha(observed):
            raise HandoffError(f"强制验收需要先读到环境版本：{probe_error or '版本探测失败'}")
        seeded_sha = observed

        # 保留探测前的 revision：不能把探测过程中发生的取消/重新交付当成本轮起点。
        def seed_deployed(t: dict) -> None:
            # 把环境当前 SHA 同时记为 target/observed，让任务合法进入 deployed；
            # 不是伪造——它正是环境此刻真实运行的提交（上面 probe 读到）。
            if t["status"] == "cancelled":
                raise TransitionError(f"{task_id}: 已取消的任务无法直接进入验收")
            require_snapshot(t, task)
            set_aligned_deployment(t, env, observed, observed)
            t["result"].pop("verification_outcome", None)
            t["failure"] = None
            t["status"] = "deployed"

        task = store.update(
            task_id,
            expected_revision=task["revision"],
            mutate=seed_deployed,
            event_type="deployment.completed",
            summary=f"强制验收：以环境当前版本 {observed[:12]} 为目标",
            metadata={"target_sha": observed, "observed_sha": observed, "force": True},
        )
        target_sha = observed

    proven_observed = seeded_sha
    if task["status"] in PENDING_DEPLOYMENT and not force_no_target:
        outcome = wait_for_deployment(
            env,
            target_sha,
            config.deploy_poll,
            probe=probe,
            sleep=_sleep,
            logger=_log,
            contains=contains,
        )
        if outcome.status != "deployed":
            explicit_reason = None
            if evidence_check is not None and evidence_check.get("status") == "not_included":
                explicit_reason = clean(str(evidence_check.get("reason") or ""), 500) or None
            failure = _failure_record(
                stage="deploy",
                message=explicit_reason or outcome.error or "部署尚未对齐",
                observed_sha=outcome.observed_sha,
                category="environment",
                remediation="等待部署完成并确认版本接口可达后重试 deliver",
                retryable=True,
            )

            def mark_deployment_pending(t: dict) -> None:
                require_snapshot(t, task)
                _deployment(t, "timeout" if outcome.status == "timeout" else "failed", outcome, target_sha)
                t["failure"] = failure

            store.update(
                task_id,
                expected_revision=task["revision"],
                mutate=mark_deployment_pending,
                event_type="deployment.failed",
                summary=f"部署未对齐：{clean(outcome.error or '', 120)}",
                metadata={"target_sha": target_sha, "observed_sha": outcome.observed_sha},
            )
            pending_result = {
                "id": task_id,
                "result": "deployment_not_ready",
                "target_sha": target_sha,
                "observed_sha": outcome.observed_sha,
                "error": explicit_reason or outcome.error,
                "failure": failure,
                "message": "部署尚未对齐或缺少部署证据；等后端自动重验后再试",
            }
            if evidence_check is not None:
                pending_result["evidence_check"] = evidence_check
            return pending_result
        proven_observed = outcome.observed_sha

        def mark_deployed(t: dict) -> None:
            require_snapshot(t, task)
            set_aligned_deployment(t, env, target_sha, proven_observed)
            t["failure"] = None

        task = store.transition(
            task_id,
            "deployed",
            expected_revision=task["revision"],
            summary=f"环境已包含目标 {target_sha[:12]}（当前 {proven_observed[:12]}）",
            mutate=mark_deployed,
            metadata={"target_sha": target_sha, "observed_sha": proven_observed},
        )

    observed, error = probe.fetch(env)
    contains_target, relation_error = False, None
    if not error and is_full_sha(observed):
        contains_target, relation_error = (True, None) if observed == proven_observed else contains(target_sha, observed)
    if contains_target and task["status"] == "verified":
        require_snapshot(store.get(task_id), task)
        # 已 verified 的快照也要按内容复核：历史上有过「报告没拿到观测却判通过」
        # 的单子，重新 deliver 时不能因为状态已经是 verified 就放行。
        if gap := acceptance_report.missing_evidence_reason(task, observed_sha=observed):
            raise ConflictError(f"已验收快照缺少本轮业务证据（{gap}），请先运行 reverify")
        already = {
            "id": task_id, "result": "already_verified", "checks": task["result"]["checks"],
            "target_sha": target_sha, "observed_sha": observed,
            "message": "当前环境已包含交付提交；结构化检查是历史结果，前端联调通过后再 accept",
        }
        if evidence_check is not None:
            already["evidence_check"] = evidence_check
        return already
    if not contains_target:
        detail = error or relation_error
        if not detail and evidence_check is not None and evidence_check.get("status") == "not_included":
            detail = evidence_check.get("reason")
        detail = detail or "环境提交不包含目标提交"
        failure = _failure_record(
            stage="deploy",
            message=detail,
            observed_sha=observed,
            category="environment",
            expected=f"环境提交包含目标 {target_sha}",
            actual=observed or "无法读取环境提交",
            remediation="检查版本接口和部署状态，等后端 Worker 发布当前版本的部署证据后重试 deliver",
            retryable=True,
        )

        def record_environment_drift(t: dict) -> None:
            require_snapshot(t, task)
            # 不用未证明的 SHA 覆盖历史部署，也不把环境问题当成任务失败。
            if t["status"] == "verifying":
                state.assert_transition("verifying", "deployed", task_id)
                t["status"] = "deployed"
            t["result"].pop("verification_outcome", None)
            t["failure"] = failure

        if task["status"] != "verified":
            store.update(
                task_id,
                expected_revision=task["revision"],
                mutate=record_environment_drift,
                event_type="verification.deferred",
                summary="环境版本未证明包含目标任务，验收延期",
                metadata={"target_sha": target_sha, "observed_sha": observed},
            )
        drift_result = {
            "id": task_id,
            "result": "environment_drift",
            "target_sha": target_sha,
            "observed_sha": observed,
            "failure": failure,
            "message": "环境版本落后、分叉或暂时无法证明包含目标提交；任务未判失败，可稍后重验",
        }
        if evidence_check is not None:
            drift_result["evidence_check"] = evidence_check
        return drift_result

    if task["status"] == "deployed":
        def begin_verification(t: dict) -> None:
            require_snapshot(t, task)
            set_aligned_deployment(t, env, target_sha, observed)
            t["result"].pop("verification_outcome", None)
            t["failure"] = None

        task = store.transition(
            task_id,
            "verifying",
            expected_revision=task["revision"],
            summary="开始验收",
            mutate=begin_verification,
            metadata={"observed_sha": observed},
        )

    verifier = Verifier(root, config, client=configured_probe_client(config))
    # 这次验收是以哪个 revision 为基准写结论的:下面所有落盘都按它做乐观锁。
    base_revision = task["revision"]
    results = verifier.run(task, observed_sha=observed)
    final_observed, final_probe_error = probe.fetch(env)
    probe_failed = bool(final_probe_error) or not is_full_sha(final_observed)
    drifted = not probe_failed and final_observed != observed

    checks = [r.as_dict() for r in results]
    check_summary = summarize(results)
    failed = [r for r in results if r.status in ("failed", "error")]
    warnings = [r for r in failed if r.severity == "warning"]
    blocking_failures = [r for r in failed if r.severity != "warning"]
    environment_failures = [
        r
        for r in blocking_failures
        if r.failure is not None and r.failure.category == "environment"
    ]
    product_failures = [r for r in blocking_failures if r not in environment_failures]

    def mutate(t: dict) -> None:
        require_snapshot(t, task)
        t["result"]["checks"] = checks
        t["result"].pop("verification_outcome", None)
        # 自动摘要按本次检查刷新，不覆盖有来源的本轮证据。未认领任务不生成报告。
        if t["attempt"] >= 1 and acceptance_report.needs_refresh(t):
            t["result"]["report"] = {
                "attempt": t["attempt"],
                "body": _auto_report_body(t, checks, observed, target_sha),
                "source": "engine",
            }
        # 漂移只记在失败记录里，不允许把未经证明的新版本写成已对齐。
        if not (probe_failed or drifted):
            set_aligned_deployment(t, env, target_sha, observed)

    # 对端(另一台机器上的同一个交接仓)可能在我们跑检查的这段时间里已经写下了
    # 同一轮结论。再写一遍只会产生"语义重复分叉":两端各有一份 r+1 快照,rebase
    # 必冲突,整个交接仓卡死。读到对端已是终态就直接复用它的结论,不再重复落盘。
    peer = store.get(task_id)
    peer_result = None
    peer_gap = acceptance_report.missing_evidence_reason(peer, observed_sha=observed)
    if peer["status"] == "verified" and peer_gap is None:
        peer_result = "verified"
    elif peer["status"] == "failed":
        peer_result = "failed"
    elif peer["status"] == "deployed":
        if (peer.get("failure") or {}).get("category") == "environment":
            peer_result = "verification_deferred"
        elif (peer["result"].get("verification_outcome") == acceptance_report.AWAITING_BUSINESS_EVIDENCE
              and peer_gap):
            peer_result = acceptance_report.AWAITING_BUSINESS_EVIDENCE
    if (
        peer_result
        and peer["revision"] > base_revision
        and delivery_identity(peer) == delivery_identity(task)
        and peer["acceptance"] == task["acceptance"]
        and peer.get("require_business_evidence") is task.get("require_business_evidence")
        and not (probe_failed or drifted)
        and peer["deployment"].get("observed_sha") == observed
    ):
        reused = {
            "id": task_id,
            "result": peer_result,
            "summary": summarize(results),
            "checks": peer["result"].get("checks") or checks,
            "observed_sha": peer["deployment"].get("observed_sha"),
            "deduplicated": True,
            "message": "对端已写入同一轮验收结论,沿用对端结果,未重复落盘",
        }
        if peer_result == acceptance_report.AWAITING_BUSINESS_EVIDENCE:
            reused.update(status="deployed", message=acceptance_report.AWAITING_MESSAGE, evidence_gap=peer_gap)
        if peer.get("failure"):
            reused["failure"] = peer["failure"]
        return reused

    if probe_failed or drifted:
        if probe_failed:
            message = f"验收后无法重新确认环境版本：{final_probe_error or '版本探测失败'}"
            actual = final_probe_error or "无法读取环境提交"
            remediation = "确认版本接口、DNS 和网络恢复后重新运行 deliver"
        else:
            message = (
                f"验收期间环境 SHA 变化（{(observed or 'unknown')[:12]} → "
                f"{(final_observed or 'unknown')[:12]}），结果不可信"
            )
            actual = final_observed
            remediation = "等待环境版本稳定后重新运行 deliver"
        failure = _failure_record(
            stage="verification",
            message=message,
            observed_sha=final_observed or observed,
            category="environment",
            expected=observed,
            actual=actual,
            remediation=remediation,
            retryable=True,
        )

        def defer_drifted_verification(t: dict) -> None:
            state.assert_transition(t["status"], "deployed", task_id)
            mutate(t)
            t["status"] = "deployed"
            t["failure"] = failure

        written = store._write(
            task_id,
            defer_drifted_verification,
            event_type="verification.deferred",
            summary="环境漂移，验收延期且结果不采信",
            metadata={"target_sha": target_sha, "observed_sha": final_observed or observed},
            expected_revision=base_revision,
        )
        _record_verification_report(store, written, outcome="verification_deferred",
                                    observed_sha=final_observed or observed, check_summary=check_summary)
        return {
            "id": task_id,
            "result": "verification_deferred",
            "summary": check_summary,
            "checks": checks,
            "failure": failure,
            "message": "验收后无法确认环境版本稳定；任务未判失败，可稍后重验",
        }

    if environment_failures and not product_failures:
        first = environment_failures[0]
        detail = first.failure
        failure = _failure_record(
            stage="verification",
            message=detail.message if detail else (first.output or first.id),
            check_id=first.id,
            observed_sha=final_observed,
            severity=first.severity,
            category="environment",
            expected=detail.expected if detail else None,
            actual=detail.actual if detail else None,
            remediation=detail.remediation if detail else "确认验收环境可达后重试 deliver",
            retryable=True,
        )

        def defer_environment_failure(t: dict) -> None:
            state.assert_transition(t["status"], "deployed", task_id)
            mutate(t)
            t["status"] = "deployed"
            t["failure"] = failure

        written = store._write(
            task_id,
            defer_environment_failure,
            event_type="verification.deferred",
            summary=f"验收环境异常，延期重试：{first.id}",
            metadata={"failed_checks": ",".join(r.id for r in environment_failures)},
            expected_revision=base_revision,
        )
        _record_verification_report(store, written, outcome="verification_deferred",
                                    observed_sha=final_observed, check_summary=check_summary)
        return {
            "id": task_id,
            "result": "verification_deferred",
            "summary": check_summary,
            "checks": checks,
            "observed_sha": final_observed,
            "failure": failure,
            "message": "仅检测到环境类异常；任务未判失败，可稍后重验",
        }

    if product_failures:
        first = product_failures[0]
        detail = first.failure
        failure = _failure_record(
            stage="verification",
            message=detail.message if detail else (first.output or first.id),
            check_id=first.id,
            observed_sha=final_observed,
            severity=first.severity,
            category=detail.category if detail else "internal",
            expected=detail.expected if detail else None,
            actual=detail.actual if detail else None,
            remediation=detail.remediation if detail else None,
            retryable=detail.retryable if detail else False,
        )
        written = store._write(
            task_id,
            lambda t: (
                state.assert_transition(t["status"], "failed", task_id),
                mutate(t),
                t.__setitem__("failure", failure),
                t.__setitem__("status", "failed"),
            ),
            event_type="verification.completed",
            summary=f"验收失败：{first.id}",
            metadata={"failed_checks": ",".join(r.id for r in product_failures)},
            expected_revision=base_revision,
        )
        _record_verification_report(store, written, outcome="failed",
                                    observed_sha=final_observed, check_summary=check_summary)
        return {
            "id": task_id,
            "result": "failed",
            "summary": check_summary,
            "checks": checks,
            "observed_sha": final_observed,
            "failure": failure,
        }

    if reason := acceptance_report.missing_evidence_reason(task, observed_sha=final_observed):
        waiting = acceptance_report.AWAITING_BUSINESS_EVIDENCE

        def await_evidence(t: dict) -> None:
            mutate(t)
            t["result"]["verification_outcome"] = waiting
            t["failure"] = None

        written = store.transition(
            task_id, "deployed", expected_revision=base_revision, mutate=await_evidence,
            event_type="verification.deferred", summary=acceptance_report.AWAITING_MESSAGE,
            metadata={"outcome": waiting, "observed_sha": observed,
                      "warning_count": len(warnings), "evidence_gap": reason},
        )
        response = {
            "id": task_id, "result": waiting, "status": "deployed",
            "summary": check_summary, "checks": checks, "warning_count": len(warnings),
            "target_sha": target_sha, "observed_sha": observed,
            # message 保持既有文案（前端与测试都按它判断），原因另放 evidence_gap：
            # 改掉 message 会让既有对接方「看不出这是什么状态」。
            "message": acceptance_report.AWAITING_MESSAGE,
            "evidence_gap": reason,
        }
        request = _request_frontend_evidence(
            store, config, written, observed=final_observed, allowed=True,
        )
        if request is not None:
            response["frontend_evidence_request"] = request
        return response

    written = store._write(
        task_id,
        lambda t: (
            state.assert_transition(t["status"], "verified", task_id),
            mutate(t),
            t.__setitem__("failure", None),
            t.__setitem__("status", "verified"),
        ),
        event_type="verification.completed",
        summary=(
            f"{len(results)} 项检查通过，含 {len(warnings)} 项警告"
            if warnings
            else f"{len(results)} 项检查全部通过"
        ),
        metadata={"observed_sha": final_observed, "warning_count": len(warnings)},
        expected_revision=base_revision,
    )
    # 把完成通知入队结果暴露给调用方（面板/CLI），不再静默丢弃。
    notification_result = written.get("_completion_notification")
    _record_verification_report(store, written, outcome="verified",
                                observed_sha=final_observed, check_summary=check_summary)
    result = {
        "id": task_id,
        "result": "verified",
        "summary": check_summary,
        "checks": checks,
        "warning_count": len(warnings),
        "target_sha": target_sha,
        "observed_sha": observed,
    }
    if evidence_check is not None:
        result["evidence_check"] = evidence_check
    if notification_result is not None:
        result["completion_notification"] = notification_result
    return result


def _failure_record(
    *,
    stage: str,
    message: str,
    check_id: str | None = None,
    observed_sha: str | None = None,
    severity: str = "blocking",
    category: str = "environment",
    expected: str | None = None,
    actual: str | None = None,
    remediation: str | None = None,
    retryable: bool = False,
) -> dict:
    """任务级结构化失败；非 failed 状态也可记录可重试的环境异常。"""
    return {
        "stage": stage,
        "message": clean(message, 4000),
        "check_id": check_id,
        "severity": severity,
        "category": category,
        "expected": clean(expected, 1000) if expected else None,
        "actual": clean(actual, 1000) if actual else None,
        "remediation": clean(remediation, 1000) if remediation else None,
        "observed_sha": observed_sha,
        "retryable": retryable,
        "at": iso(),
    }


def _deployment(task: dict, status: str, outcome, target_sha: str | None = None) -> None:
    deployment = task["deployment"]
    deployment["status"] = status
    # schema 要求 deployed 及之后必须记录 target_sha 与 observed_sha；
    # 只写 observed 会让 deployed transition 在校验处挂掉
    if target_sha:
        deployment["target_sha"] = target_sha
    deployment["observed_sha"] = outcome.observed_sha
    deployment["updated_at"] = iso()
    deployment["error"] = clean(outcome.error or "", 2000) if status != "deployed" else None


def current_agent_session() -> tuple[str, str]:
    """当前前端会话的 (执行器, 会话 id)，用于把完成事件排回原会话。

    codex 设 CODEX_THREAD_ID；dsh 设 DSH_SESSION_ID（形如 session-<uuid>）。
    都没有就返回 ("", "")——调用方自己决定是否要报错。
    """
    codex = (os.environ.get("CODEX_THREAD_ID") or "").strip()
    if codex:
        return "codex", codex
    dsh = (os.environ.get("DSH_SESSION_ID") or "").strip()
    if dsh:
        return "dsh", dsh
    return "", ""


def _frontend_executor(explicit: str | None, session_id: str) -> str:
    """--executor 明确给了就用，否则按会话 id 的形状推断。"""
    if explicit:
        return explicit
    return "dsh" if session_id.startswith("session-") else "codex"


_sleep = time.sleep
_log = lambda msg: print(msg, file=sys.stderr, flush=True)  # noqa: E731


def cmd_worker(args, config: Config) -> dict:
    from .worker import Worker, WorkerOptions

    listen = _parse_listen(args.listen, config) if args.listen else None
    if args.once and listen:
        raise ConfigError("--once 与 --listen 不能同时使用")
    poll_interval = args.poll_interval
    if poll_interval is None:
        poll_interval = 0 if listen else 15
    if poll_interval < 0:
        raise ConfigError("--poll-interval 不能为负数")

    options = WorkerOptions(
        worker_id=args.worker,
        lease_seconds=args.lease_seconds,
        codex_timeout_seconds=args.codex_timeout,
        auto_merge=args.auto_merge,
        auto_commit=args.auto_commit,
        wait_deployment=args.wait_deployment,
        poll_interval_seconds=poll_interval,
        target_role=args.role,
        keep_worktree=args.keep_worktree,
    )
    codex = CodexRunner(
        binary=args.codex_bin,
        timeout_seconds=args.codex_timeout,
        log_dir=config.root / ".handoff-run" / "logs",
        model=args.codex_model or config.codex.model,
        persist=config.codex.persist_thread,
        sandbox=config.codex.sandbox,
        # 密钥从配置的文件读入注入 agent 进程；不依赖启动 worker 的终端环境
        env_extra={**(config.codex.env or {}), **_secret_files.agent_env(config)},
    )
    # host 不在这里定：由 worker 按目标仓库的 config host 现场构造（github / local / null）
    wake_event = threading.Event() if listen else None
    worker = Worker(config.root, config, options, codex=codex, wake_event=wake_event)
    if args.once:
        processed = worker.run_once()
        return {"processed": processed, "worker": args.worker}
    wake_server = None
    if listen:
        wake_server = notification.WakeServer(
            config.root, config.notifications, wake_event,
            on_deployment_check=worker.handle_deployment_check if args.role == "backend" else None,
        )
        host, port = wake_server.start(*listen)
        print(f"局域网通知监听 http://{host}:{port}{notification.WAKE_PATH}", file=sys.stderr, flush=True)
    try:
        worker.run_forever()
    finally:
        if wake_server is not None:
            wake_server.stop()
    return {"worker": args.worker, "status": "stopped"}


def _parse_listen(value: str, config: Config) -> tuple[str, int]:
    text = value.strip()
    if text == "config":
        return config.notifications.listen_host, config.notifications.listen_port
    if ":" not in text:
        raise ConfigError("--listen 格式应为 HOST:PORT，或写 config")
    host, raw_port = text.rsplit(":", 1)
    host = host.strip("[]")
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise ConfigError("--listen 端口不是整数") from exc
    return host, port


def cmd_notifier(args, config: Config) -> dict:
    notifier = notification.Notifier(config.root, config.notifications)
    if args.once:
        return notifier.send_due(limit=args.limit)
    notifier.run_forever(interval_seconds=args.interval, logger=lambda msg: print(msg, file=sys.stderr, flush=True))
    return {"status": "stopped"}


def cmd_resend_completed(args, config: Config) -> dict:
    """手动把某个任务的完成通知再发一次到前端监听端口。"""
    store = TaskStore(config.root, config, push=False)
    task = store.get(args.task_id)
    return notification.replay_task_completed(
        config.root,
        config.notifications,
        task,
        dry_run=args.dry_run,
        store_commit=store.task_commit(args.task_id),
    )


def cmd_reconcile_completed(args, config: Config) -> dict:
    """对账：给漏发完成通知的终态任务补发 task.completed。

    默认只报告不投递——历史积压的任务可能有一堆，一次性把它们翻出来重发会
    给前端灌一串迟到的完成事件。确认清单无误后再加 `--apply` 真正补发。

    `--task-id` 只查一个任务；否则扫描全部 verified/failed 任务。
    """
    store = TaskStore(config.root, config, push=False)
    if args.task_id:
        # 只读对账不走 sync：它会 reset --hard，工作区有未提交改动时直接报错，
        # 而「补发漏掉的通知」不该被本地的无关改动挡住。
        tasks = [store.peek(args.task_id)]
    else:
        tasks = store.peek_tasks(status=["verified", "failed"])
    return notification.reconcile_completed(
        config.root,
        config.notifications,
        tasks,
        store.task_commit,
        dry_run=not args.apply,
    )


def cmd_register_session(args, config: Config) -> dict:
    """显式登记任务应恢复到哪个前端会话。"""
    TaskStore(config.root, config, push=False).get(args.task_id)
    detected_executor, detected_session = current_agent_session()
    thread_id = (args.thread or detected_session).strip()
    if not thread_id:
        raise SchemaError("缺少 --thread，且当前环境没有 CODEX_THREAD_ID / DSH_SESSION_ID")
    executor = _frontend_executor(args.executor or detected_executor, thread_id)
    workspace = args.workspace or str(Path.cwd())
    FrontendDispatcher(
        config.root,
        config.notifications,
        codex_binary=config.codex.binary,
    ).register(
        args.task_id,
        thread_id=thread_id,
        workspace=workspace,
        executor=executor,
    )
    return {
        "task_id": args.task_id,
        "executor": executor,
        "thread_id": thread_id,
        "workspace": str(Path(workspace).expanduser().resolve()),
        "status": "registered",
    }


def cmd_frontend_listener(args, config: Config) -> dict:
    """接收完成事件及非终态提示，派发回登记的原前端会话。"""
    dispatcher = FrontendDispatcher(
        config.root,
        config.notifications,
        codex_binary=config.codex.binary,
    )
    if args.once:
        return dispatcher.send_due(limit=args.limit)

    listen = _parse_listen(args.listen, config)
    server = notification.WakeServer(
        config.root,
        config.notifications,
        on_event=dispatcher.enqueue,
    )
    host, port = server.start(*listen)
    print(
        f"前端完成通知监听 http://{host}:{port}{notification.COMPLETE_PATH}",
        file=sys.stderr,
        flush=True,
    )
    try:
        while True:
            result = dispatcher.send_due(limit=args.limit)
            if result["sent"] or result["failed"]:
                print(json.dumps(result, ensure_ascii=False), file=sys.stderr, flush=True)
            time.sleep(max(0.1, args.interval))
    finally:
        server.stop()
    return {"status": "stopped"}


def cmd_frontend_completions(args, config: Config) -> dict:
    """查询完成事件及非终态提示的本地接收与派发历史。"""
    sessions = FrontendSessions(config.notifications.session_path(config.root))
    return sessions.completion_history(
        task_id=args.task_id,
        dispatch_state=args.state,
        limit=args.limit,
    )


def cmd_admin(args, config: Config) -> dict:
    from .admin import indexer, server

    if args.action == "index":
        idx = indexer.Indexer(config)
        if args.rebuild:
            return idx.rebuild()
        return idx.index_incremental()
    if args.action == "serve":
        server.serve(config, host=args.host, port=args.port)
        return {"status": "stopped"}
    raise ConfigError(f"未知 admin 动作: {args.action}")


_EDGE_PATHS = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)


def _open_panel_window(url: str) -> bool:
    """用 Edge 应用窗口打开面板（无地址栏独立窗口）；失败退回默认浏览器。"""
    if os.name == "nt":
        for candidate in _EDGE_PATHS:
            if Path(candidate).is_file():
                subprocess.Popen([candidate, f"--app={url}"], close_fds=True)
                return True
    import webbrowser

    return webbrowser.open(url)


def cmd_panel(args, config: Config) -> dict:
    from .panel.server import PanelServer
    from .panel.service import PanelService

    role = args.role
    if role == "frontend" and args.mode:
        raise ConfigError("前端面板不支持 --mode；执行模式只属于后端面板")
    service = PanelService(config.root, config, role=role)
    if args.mode:
        service.set_mode({"mode": args.mode})
    host = args.host or config.panel.host
    port = args.port if args.port is not None else config.panel.port
    server = PanelServer(service, host=host, port=port, role=role)
    actual_host, actual_port = server.start()
    url = f"http://{actual_host}:{actual_port}/"
    if args.mode == "auto":
        service.set_mode({"mode": "auto"})  # 立即启动自动循环与唤醒监听
    opened = False
    if not args.no_open and config.panel.open_browser:
        opened = _open_panel_window(url)
    print(f"面板已启动: {url}" + (f"（{'已开窗口' if opened else '请自行打开浏览器'}）" if not args.no_open else ""), file=sys.stderr, flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print("正在停止面板…", file=sys.stderr, flush=True)
    finally:
        service.shutdown()
        server.stop()
    return {"status": "stopped"}


def cmd_events(args, config: Config) -> dict:
    directory = config.root / config.store.events_dir / args.task_id
    events = []
    if directory.is_dir():
        for path in sorted(directory.glob("*.json")):
            # 跳过 _atomic_write 被硬杀时残留的 .tmp-*.json，避免同一事件重复出现。
            if path.name.startswith("."):
                continue
            with open(path, "r", encoding="utf-8") as fh:
                events.append(json.load(fh))
    return {"task_id": args.task_id, "count": len(events), "events": events}


def cmd_state_machine(args, config: Config) -> dict:
    return state.describe_all()

def cmd_session(args, config: Config) -> dict:
    """把任务背后的执行器会话交出来：session id、worktree、resume 命令。"""
    store = TaskStore(config.root, config, push=False)
    task = store.get(args.task_id)
    result = task["result"]
    executor = result.get("executor") or "codex"
    thread = result.get("executor_session_id") or result.get("codex_thread_id")
    worktree = result.get("worktree")
    worktree_exists = bool(worktree) and Path(worktree).is_dir()

    resume = None
    resume_exec = None
    if thread and worktree_exists:
        if executor == "zcode":
            resume = f"cd {worktree} && zcode -r {thread}"
            resume_exec = f"zcode -p --resume {thread} --output-format json"
        else:
            resume = f"cd {worktree} && codex resume {thread}"
            resume_exec = f"codex exec resume {thread} -C {worktree} -"
    elif thread:
        if executor == "zcode":
            resume = f"zcode -r {thread}"
        else:
            # cwd 不在了也能按 id 找，但 Codex 会回到记录的 cwd
            resume = f"codex resume --all {thread}"

    return {
        "id": task["id"],
        "status": task["status"],
        "attempt": task["attempt"],
        "executor": executor,
        "thread_id": thread,
        "worktree": worktree,
        "worktree_exists": worktree_exists,
        "resume": resume,
        "resume_exec": resume_exec,
        "log_dir": str(config.root / ".handoff-run" / "logs" / task["id"]),
        "pr": result.get("pr_url"),
        "merge_sha": result.get("merge_sha"),
    }


def cmd_start_session(args, config: Config) -> dict:
    """把发单说明交给同项目 DSH 新会话；本命令不创建交接任务。"""
    source_session = args.source_session if args.source_session is not None else os.environ.get("DSH_SESSION_ID", "")
    for name, value in (("source-session", source_session), ("request-id", args.request_id), ("title", args.title)):
        if value is not None and any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise SchemaError(f"--{name} 不能含控制字符")
    source_session = source_session.strip()
    if not source_session:
        raise SchemaError("缺少 DSH 源会话：请从 DSH 会话执行，或显式传 --source-session")
    request_id = args.request_id.strip()
    if not request_id:
        raise SchemaError("--request-id 不能为空；重试必须复用同一个 request id")
    source_path = Path(args.source_path).expanduser().resolve()
    if not source_path.is_dir():
        raise SchemaError(f"前端工作区不存在或不是目录: {source_path}")
    prompt_path = Path(args.from_file).expanduser()
    try:
        text = prompt_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise SchemaError(f"无法读取 UTF-8 发单说明: {prompt_path}") from exc
    if not text.strip():
        raise SchemaError("发单说明不能为空")
    title = args.title.strip() if args.title is not None else None
    if title == "":
        raise SchemaError("--title 不能为空")
    # 路径属于 CLI 环境。宿主仍以源会话定位 workspace/cwd，不接收外部 cwd 覆盖。
    context = (
        "前端交接上下文（以下路径属于 handoffctl 执行环境，不用于切换 DSH 项目）：\n"
        f"前端仓库 --source-path: {source_path}\n"
        f"交接仓 --root: {config.root}\n\n"
    )
    bridge = DshBridge.from_config(
        url=config.notifications.dsh_bridge_url,
        token_env=config.notifications.dsh_bridge_token_env,
        timeout=max(60.0, config.notifications.request_timeout_seconds),
    )
    try:
        result = bridge.start_session(source_session, context + text, request_id=request_id, title=title)
    except ExecutionError as exc:
        exc.context.update(
            source_session_id=source_session,
            request_id=request_id,
            note="结果未确认时，先用相同 request-id、说明和参数重试或核实目标会话；确认未交接前不得另建会话或在旧会话补发",
        )
        raise
    return {
        "accepted": True,
        "handoff_status": "queued",
        "executor": "dsh",
        "session_id": result["sessionId"],
        "source_session_id": result["sourceSessionId"],
        "request_id": result["requestId"],
        "workspace_id": result["workspaceId"],
        "cwd": result["cwd"],
        "note": "新会话已接收发单说明；交接任务是否创建须以新会话的 create 结果为准",
    }


def cmd_notify(args, config: Config) -> dict:
    """把一句话推进已有的 Codex 会话（codex queue）。

    需要目标会话跑在同一台机器的 app-server 上；跨机器用 codex queue --remote。
    """
    message = args.message.strip()
    if not message:
        raise SchemaError("--message 不能为空")
    codex = executil.require("codex", env_var="HANDOFF_CODEX")
    argv = [codex, "queue", "--thread", args.thread, "--message", message]
    if args.dry_run:
        return {"thread": args.thread, "command": " ".join(argv), "sent": False}
    result = run(argv, timeout=60, check_env=False)
    if not result.ok:
        raise ExecutionError(
            "推送消息失败（会话可能不在本机 app-server 上，或已结束）",
            stderr=clean(result.stderr, 800),
        )
    return {"thread": args.thread, "sent": True}


def cmd_clean_worktrees(args, config: Config) -> dict:
    """清理已经不需要 resume 的 worktree。默认只列不动手。"""
    store = TaskStore(config.root, config, push=False)
    statuses = {t["id"]: t["status"] for t in store.list_tasks()}
    root = config.root / ".handoff-run" / "worktrees"
    dead_status = {"verified", "frontend_accepted", "cancelled"}
    candidates: list[Path] = []
    if not root.is_dir():
        return {"candidates": [], "removed": [], "applied": False}
    for task_dir in sorted(root.iterdir()):
        if not task_dir.is_dir():
            continue
        status = statuses.get(task_dir.name)
        forced = args.task == task_dir.name
        if forced or status is None or status in dead_status:
            for attempt in sorted(task_dir.iterdir()):
                if attempt.is_dir():
                    candidates.append(attempt)

    if args.task:
        candidates = [c for c in candidates if c.parent.name == args.task]

    removed: list[str] = []
    if args.apply:
        for path in candidates:
            caches = sorted((config.root / ".handoff-run" / "repo-cache").glob("*"))
            done = False
            for cache in caches:
                if not (cache / ".git").exists():
                    continue
                res = git(cache, "worktree", "remove", "--force", str(path))
                if res.ok:
                    removed.append(str(path))
                    done = True
                    break
                git(cache, "worktree", "prune")
                if not path.exists():
                    removed.append(str(path))
                    done = True
                    break
            if not done:
                removed.append(f"{path}（未找到所属 clone，需手工处理）")

    return {
        "candidates": [str(c) for c in candidates],
        "removed": removed,
        "applied": bool(args.apply),
        "hint": "加 --apply 才真的删除；这些目录里有 codex 会话的 cwd",
    }


def cmd_doctor(args, config: Config) -> dict:
    role = None if args.role == "all" else args.role
    checks = doctor.run(config, role=role)
    summary = doctor.summarize(checks)
    code = 0 if summary["ok"] else 1
    if getattr(args, "json", False):
        return {**summary, "_exit": code}
    print(doctor.render(checks))
    return {"_exit": code, "_silent": True}


# ---------------------------------------------------------------------------
# argparse
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    # default=SUPPRESS：子命令未显式给出时不要覆盖主命令已解析的值
    common.add_argument("--root", default=argparse.SUPPRESS, help="交接仓根目录（默认向上查找 config/repositories.yaml）")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出 JSON")

    parser = argparse.ArgumentParser(prog="handoffctl", description="Handoff Engine CLI", parents=[common])
    sub = parser.add_subparsers(dest="command", required=True)

    def _sub(name: str, **kwargs):
        # 让 --root/--json 在子命令前后都能用
        return sub.add_parser(name, parents=[common], **kwargs)

    p = _sub("create", help="创建任务单")
    p.add_argument("--from-file", required=True, help="任务草稿 JSON")
    p.add_argument("--source-path", help="前端仓库本地路径，用于读取 HEAD 并识别仓库")
    p.add_argument("--source-repo", help="显式指定 source.repo（默认从 --source-path 的 origin 识别）")
    p.add_argument("--target", help="显式指定目标后端仓库 id")
    p.add_argument("--environment", help="显式指定验收环境名")
    p.add_argument("--require-business-evidence", action="store_true", help="验收通过前必须提交本轮业务证据")
    p.add_argument("--contract")
    p.add_argument("--contract-kind", default="openapi", choices=["openapi", "jsonschema", "graphql", "typescript", "text"])
    p.add_argument("--attachment", action="append")
    p.add_argument(
        "--source-thread",
        help="完成后要恢复的前端会话 id（默认 CODEX_THREAD_ID 或 DSH_SESSION_ID）",
    )
    p.add_argument(
        "--source-executor",
        choices=["codex", "dsh"],
        help="前端会话类型（默认从环境变量或 id 形状推断）",
    )
    p.add_argument("--source-workspace", help="恢复原会话时使用的前端工作区（默认 --source-path 或当前目录）")
    p.add_argument(
        "--allow-shared-session", action="store_true",
        help="仅在用户明确要求留在原会话时使用；允许一个会话关联多张任务",
    )
    p.add_argument(
        "--confirm-split-exception", action="store_true",
        help="仅在用户确认任务不可拆时使用；须在草稿 split_exception 中写具体理由",
    )
    p.add_argument(
        "--no-session-register",
        action="store_true",
        help="已禁用；创建任务必须登记原前端会话",
    )
    p.add_argument("--no-push", action="store_true")
    p.add_argument(
        "--provision-secrets",
        action="store_true",
        help="创建前把本机验收密钥经已签名通道加密推给后端自动写入（需后端开启 provision_enabled）",
    )
    p.set_defaults(func=cmd_create)

    p = _sub("show", help="查看任务")
    p.add_argument("task_id")
    p.set_defaults(func=cmd_show)

    p = _sub("report", help="读取交接仓中当前 attempt 的共享验收报告")
    p.add_argument("task_id")
    p.set_defaults(func=cmd_report)

    p = _sub("conversation", help="查看任务协作消息，或从原前端会话发送协作请求")
    p.add_argument("task_id")
    action = p.add_mutually_exclusive_group()
    action.add_argument("--message", help="按消息 ULID 读取一条协作消息")
    action.add_argument("--from-file", help="发送 UTF-8 文本文件中的协作请求")
    p.add_argument("--request-id", help="发送时必填；重试必须复用的请求 ID")
    p.add_argument(
        "--kind", choices=["question", "change"],
        help="默认 question；change 需配置 panel.conversation_changes: true 且由后端人工审批，不会自动合并或部署",
    )
    p.set_defaults(func=cmd_conversation)

    p = _sub("agent-question", help="读取后端提问，或从原前端会话结构化答复/转人工")
    p.add_argument("task_id")
    p.add_argument("question_id")
    action = p.add_mutually_exclusive_group()
    action.add_argument("--answer-stdin", action="store_true", help="从标准输入读 UTF-8 JSON 回答数组")
    action.add_argument("--human", action="store_true", help="无法可靠自动作答，交由任务面板人工回答")
    p.set_defaults(func=cmd_agent_question)

    p = _sub("submit-evidence", help="为已部署任务补交本轮脱敏业务证据")
    p.add_argument("task_id")
    p.add_argument("--attempt", required=True, type=int)
    p.add_argument("--from-file", required=True, help="包含证据正文的 UTF-8 文件")
    p.add_argument("--role", choices=("backend", "frontend"),
                   help="按场景分工的任务必填：仅提交自己负责的场景")
    p.add_argument("--actor")
    p.add_argument("--no-push", action="store_true")
    p.set_defaults(func=cmd_submit_evidence)

    p = _sub("list", help="列出任务")
    p.add_argument("--status", action="append")
    p.set_defaults(func=cmd_list)

    p = _sub("delete", help="永久删除任务及其事件、契约和附件")
    p.add_argument("task_ids", nargs="*")
    p.add_argument("--all", action="store_true", help="删除当前交接仓中的全部任务")
    p.add_argument("--yes", action="store_true", help="确认执行删除")
    p.add_argument("--no-push", action="store_true")
    p.set_defaults(func=cmd_delete)

    p = _sub("validate", help="校验所有任务单")
    p.set_defaults(func=cmd_validate)

    p = _sub("transition", help="手动状态转换（受白名单约束）")
    p.add_argument("task_id")
    p.add_argument("--to", required=True, choices=list(state.STATUSES))
    p.add_argument("--expected-revision", type=int)
    p.add_argument("--reason", help="事件摘要；--to failed 时必填，并写入 failure.message")
    p.add_argument(
        "--failure-stage",
        default="verification",
        choices=[
            "validation", "claim", "workspace", "codex", "gate", "push",
            "pr", "merge", "deploy", "verification", "internal",
        ],
        help="--to failed 时写入 failure.stage（默认 verification）",
    )
    p.add_argument("--actor", default="cli")
    p.add_argument("--no-push", action="store_true")
    p.set_defaults(func=cmd_transition)

    p = _sub("record-result", help="回填目录模式人工提交后的 head_sha / branch")
    p.add_argument("task_id")
    p.add_argument("--head-sha", help="已推送的提交（40 位十六进制）")
    p.add_argument("--branch", help="提交所在分支（如 develop）")
    p.add_argument(
        "--pr",
        help=(
            "已创建的 PR 链接。人工补齐交付（例如执行器中途失败、由人提交推送建 PR）时"
            "必须给：恢复推进靠 result.pr_number 区分「PR 模式」与「目录模式」，"
            "缺了它会把有分支有提交的 PR 任务当成目录模式，进而索要 result.worktree 并报"
            "「任务没有可用的工作目录」。"
        ),
    )
    p.add_argument("--note", help="写进 result.notes 的说明")
    p.add_argument("--reason", help="事件摘要")
    p.add_argument("--expected-revision", type=int)
    p.add_argument("--actor", default="cli")
    p.add_argument("--no-push", action="store_true")
    p.set_defaults(func=cmd_record_result)

    p = _sub("amend", help="受控修订未通过验收任务的验收契约（verification 失败或 deployed）")
    p.add_argument("task_id")
    p.add_argument("--from-file", required=True, help="包含 acceptance 和 requirement_replacements 的 JSON")
    p.add_argument("--contract", help="替换后的契约文件")
    p.add_argument("--reason", required=True)
    p.add_argument("--expected-revision", type=int)
    p.add_argument("--actor", default="cli")
    p.add_argument("--no-push", action="store_true")
    p.set_defaults(func=cmd_amend)

    p = _sub("reverify", help="修正验收契约后重新验收，不增加 attempt")
    p.add_argument("task_id")
    p.add_argument("--reason", required=True)
    p.add_argument("--expected-revision", type=int)
    p.add_argument("--actor", default="cli")
    p.add_argument("--no-push", action="store_true")
    p.set_defaults(func=cmd_reverify)

    p = _sub("accept", help="前端验收通过：标记为 frontend_accepted（终态）")
    p.add_argument("task_id")
    p.add_argument("--reason", default="前端验收通过")
    p.add_argument("--expected-revision", type=int)
    p.add_argument("--actor", default="cli")
    p.add_argument("--no-push", action="store_true")
    p.set_defaults(func=cmd_accept)

    p = _sub("unaccept", help="撤回机器自动签署的前端已验收，恢复到 verified（仅限自动验收记录）")
    p.add_argument("task_id")
    p.add_argument("--reason", default="撤回自动验收：恢复到 verified")
    p.add_argument("--expected-revision", type=int)
    p.add_argument("--actor", default="cli")
    p.add_argument("--no-push", action="store_true")
    p.set_defaults(func=cmd_unaccept)

    p = _sub("claim", help="认领任务（调试用）")
    p.add_argument("task_id")
    p.add_argument("--worker", required=True)
    p.add_argument("--lease-seconds", type=int, default=3600)
    p.add_argument("--no-push", action="store_true")
    p.set_defaults(func=cmd_claim)

    p = _sub("release", help="释放租约")
    p.add_argument("task_id")
    p.add_argument("--reason", required=True)
    p.add_argument("--actor", default="cli")
    p.add_argument("--no-push", action="store_true")
    p.set_defaults(func=cmd_release)

    p = _sub("expire-leases", help="把过期租约的任务重新入队")
    p.add_argument("--actor", default="cli")
    p.add_argument("--no-push", action="store_true")
    p.set_defaults(func=cmd_expire)

    p = _sub("deliver", help="等部署对齐并跑验收")
    p.add_argument("task_id")
    p.add_argument("--force", action="store_true", help="跳过常规状态门槛；不能跳过共享报告要求")
    p.add_argument("--no-push", action="store_true")
    p.set_defaults(func=cmd_deliver)

    p = _sub("worker", help="启动 worker")
    p.add_argument("--worker", required=True)
    p.add_argument("--role", default="backend", choices=["backend", "frontend"])
    p.add_argument("--lease-seconds", type=int, default=3600)
    p.add_argument("--codex-timeout", type=float, default=3600)
    p.add_argument("--codex-bin", default="codex")
    p.add_argument("--codex-model")
    p.add_argument(
        "--poll-interval",
        type=float,
        default=None,
        help="待处理任务的轮询间隔：无监听时默认 15 秒；启用 --listen 时默认 0（只由通知唤醒）",
    )
    p.add_argument("--listen", help="监听局域网唤醒，格式 HOST:PORT；写 config 使用 local.yaml 配置")
    p.add_argument("--auto-merge", action="store_true")
    p.add_argument("--wait-deployment", action="store_true")
    p.add_argument(
        "--auto-commit",
        action="store_true",
        help="direct 模式执行完自动提交并推送当前分支（提交信息由执行器的 commit_message 决定）",
    )
    p.add_argument("--keep-worktree", action="store_true")
    p.add_argument("--once", action="store_true")
    p.set_defaults(func=cmd_worker)

    p = _sub("notifier", help="重试发送本机 outbox 中的正向或回程局域网通知")
    p.add_argument("--once", action="store_true", help="只发送一轮后退出")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--interval", type=float, default=1)
    p.set_defaults(func=cmd_notifier)

    p = _sub("resend-completed", help="手动再发一次 task.completed 到创建任务的前端监听端口")
    p.add_argument("task_id")
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="只显示反查到的目标地址与事件内容，不实际投递",
    )
    p.set_defaults(func=cmd_resend_completed)

    p = _sub("reconcile-completed", help="对账并补发漏发的 task.completed（终态任务自愈）")
    p.add_argument("--task-id", help="只检查指定任务（默认扫描全部 verified/failed）")
    p.add_argument(
        "--apply",
        action="store_true",
        help="真正补发；默认只列出缺通知的任务与目标地址，不投递",
    )
    p.set_defaults(func=cmd_reconcile_completed)

    p = _sub("register-session", help="登记任务完成后应恢复的原前端会话")
    p.add_argument("task_id")
    p.add_argument("--thread", help="前端会话 id（默认 CODEX_THREAD_ID 或 DSH_SESSION_ID）")
    p.add_argument("--executor", choices=["codex", "dsh"], help="前端类型（默认从环境变量或 id 形状推断）")
    p.add_argument("--workspace", help="会话恢复后的工作区（默认当前目录）")
    p.set_defaults(func=cmd_register_session)

    p = _sub("frontend-listener", help="监听后端完成事件并恢复原前端会话（Codex 或 DSH）")
    p.add_argument("--listen", default="config", help="HOST:PORT；默认使用 local.yaml notifications 配置")
    p.add_argument("--once", action="store_true", help="只重试本地待派发事件，不启动监听")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--interval", type=float, default=1)
    p.set_defaults(func=cmd_frontend_listener)

    p = _sub("frontend-completions", help="查看 task.completed 的本地接收与派发历史")
    p.add_argument("--task-id", help="只查看指定任务")
    p.add_argument(
        "--state",
        default="all",
        choices=["all", "pending", "failed", "dispatched", "skipped"],
        help="按派发状态过滤（默认 all）",
    )
    p.add_argument("--limit", type=int, default=50, help="最多返回多少条记录（默认 50）")
    p.set_defaults(func=cmd_frontend_completions)

    p = _sub("events", help="查看任务事件时间线")
    p.add_argument("task_id")
    p.set_defaults(func=cmd_events)

    p = _sub("state-machine", help="打印状态转换白名单")
    p.set_defaults(func=cmd_state_machine)

    p = _sub("doctor", help="检查配置与工具链，列出还缺什么")
    p.add_argument("--role", default="all", choices=["all", "frontend", "backend"], help="只检查指定角色需要访问的仓库与检查命令")
    p.set_defaults(func=cmd_doctor)

    p = _sub("session", help="查看任务背后的 Codex 会话与 resume 命令")
    p.add_argument("task_id")
    p.set_defaults(func=cmd_session)

    p = _sub("start-session", help="在同项目新建 DSH 会话并投递发单说明（不直接创建任务）")
    p.add_argument("--from-file", required=True, help="UTF-8 发单说明文本，不是任务草稿 JSON")
    p.add_argument("--source-path", required=True, help="当前前端仓库路径，写入新会话的发单上下文")
    p.add_argument("--request-id", required=True, help="逻辑发单请求的稳定 ID；重试必须复用")
    p.add_argument("--source-session", help="DSH 源会话 id（默认 DSH_SESSION_ID）")
    p.add_argument("--title", help="可选的新会话标题")
    p.set_defaults(func=cmd_start_session)

    p = _sub("notify", help="把一句话推进已有的 Codex 会话（codex queue）")
    p.add_argument("--thread", required=True)
    p.add_argument("--message", required=True)
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_notify)

    p = _sub("clean-worktrees", help="清理已结束任务的 worktree（默认只列）")
    p.add_argument("--task")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(func=cmd_clean_worktrees)

    p = _sub("admin", help="后台索引与查询 API")
    p.add_argument("action", choices=["index", "serve"])
    p.add_argument("--rebuild", action="store_true")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.set_defaults(func=cmd_admin)

    p = _sub("panel", help="启动桌面面板（可选前端发单/验收或后端执行面板）")
    p.add_argument("--host", help="默认 127.0.0.1；只允许回环地址")
    p.add_argument("--port", type=int, help="默认 8790（8789 留给 frontend-listener）")
    p.add_argument("--no-open", action="store_true", help="不自动开窗口，自己用浏览器打开")
    p.add_argument("--role", choices=["frontend", "backend"], default="backend", help="面板职责；DSH 插件固定使用 frontend")
    p.add_argument("--mode", choices=["manual", "auto"], help="后端面板启动模式（默认沿用持久化状态）")
    p.set_defaults(func=cmd_panel)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        root_arg = getattr(args, "root", None)
        root = Path(root_arg).resolve() if root_arg else find_root()
        config = Config.load(root)
        result = args.func(args, config)
    except HandoffError as exc:
        payload = {"ok": False, **exc.as_dict()}
        if getattr(args, "json", False):
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"错误[{exc.code}]: {exc.message}", file=sys.stderr)
            for err in getattr(exc, "errors", []) or []:
                print(f"  - {err}", file=sys.stderr)
        return exc.exit_code
    out = dict(result) if isinstance(result, dict) else {"result": result}
    code = int(out.pop("_exit", 0))
    silent = bool(out.pop("_silent", False))
    payload = {"ok": code == 0, **out}
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif not silent:
        _print_human(out)
    return code


def _print_human(result) -> None:
    if isinstance(result, dict):
        for key, value in result.items():
            if isinstance(value, (dict, list)):
                print(f"{key}: {json.dumps(value, ensure_ascii=False, indent=2)}")
            else:
                print(f"{key}: {value}")
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    raise SystemExit(main())
