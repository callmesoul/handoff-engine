"""局域网任务事件：持久化 outbox、HMAC webhook、幂等 inbox。

通知只携带任务定位信息，任务内容仍以 Git 交接仓为准。task.created 唤醒
后端 worker；task.completed 由前端恢复原 Codex 会话并拉取交接仓。
协作回复和原生提问另用非终态事件，只通知原会话读取 Git 中的记录。
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets as token_secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from . import ids
from .config import NotificationConfig
from .errors import ConfigError, ExecutionError, SchemaError
from . import secrets as secret_files
from .timeutil import iso, parse

WAKE_PATH = "/v1/handoff/wake"
COMPLETE_PATH = "/v1/handoff/completed"
SECRET_PREFLIGHT_PATH = "/v1/handoff/secret-preflight"
SECRET_PROVISION_PATH = "/v1/handoff/secret-provision"
DEPLOYMENT_CHECK_PATH = "/v1/handoff/deployment-check"
DEPLOYMENT_CHECK_RESULT_PATH = "/v1/handoff/deployment-check/result"
MAX_BODY_BYTES = 16 * 1024
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_FULL_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_SCENARIO_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
FRONTEND_EVIDENCE_EVENT = "task.frontend_evidence_requested"
FRONTEND_CONVERSATION_REPLY_EVENT = "task.frontend_conversation_reply"
FRONTEND_AGENT_QUESTION_EVENT = "task.frontend_agent_question"
# Compatibility for outbox rows/producers predating the durable question deadline.
_LEGACY_QUESTION_WINDOW_SECONDS = 120
_QUESTION_RETRY_MAX_SECONDS = 5


def task_created_payload(
    *,
    task_id: str,
    revision: int,
    store_commit: str,
    reply_url: str | None = None,
) -> dict:
    payload = {
        "schema_version": 1,
        "event_id": ids.ulid(),
        "type": "task.created",
        "task_id": task_id,
        "revision": revision,
        "store_commit": store_commit,
        "occurred_at": iso(),
    }
    if reply_url:
        payload["reply_url"] = reply_url
    return payload


def task_completed_payload(*, task: dict, store_commit: str) -> dict:
    return {
        "schema_version": 1,
        "event_id": ids.ulid(),
        "type": "task.completed",
        "task_id": task["id"],
        "revision": task["revision"],
        "store_commit": store_commit,
        "occurred_at": iso(),
        "status": task["status"],
        "observed_sha": (task.get("deployment") or {}).get("observed_sha"),
        "source_repo": (task.get("source") or {}).get("repo"),
    }


def _normalize_evidence_scenario_ids(scenario_ids: list[str]) -> list[str]:
    if not isinstance(scenario_ids, (list, tuple)) or not scenario_ids:
        raise SchemaError("frontend evidence scenario_ids 必须是非空列表")
    if any(not isinstance(item, str) or not _SCENARIO_RE.fullmatch(item) for item in scenario_ids):
        raise SchemaError("frontend evidence scenario_id 格式非法")
    return sorted(set(scenario_ids))


def frontend_evidence_requested_payload(
    *, task: dict, store_commit: str, scenario_ids: list[str]
) -> dict:
    """Build an internal routing hint, never evidence or an acceptance result."""
    normalized = _normalize_evidence_scenario_ids(scenario_ids)
    deployment = task.get("deployment") or {}
    return {
        "schema_version": 1,
        "event_id": ids.ulid(),
        "type": FRONTEND_EVIDENCE_EVENT,
        "task_id": task["id"],
        "revision": task["revision"],
        "store_commit": store_commit,
        "occurred_at": iso(),
        "observed_sha": deployment.get("observed_sha"),
        "attempt": task.get("attempt"),
        "scenario_ids": normalized,
    }


def frontend_evidence_dedup_key(
    *, task_id: str, attempt: int, observed_sha: str, scenario_ids: list[str]
) -> str:
    """Stable key for one attempt/deployment/ready-scenario set (not a revision)."""
    return _json_bytes(
        {
            "type": FRONTEND_EVIDENCE_EVENT,
            "task_id": task_id,
            "attempt": attempt,
            "observed_sha": observed_sha,
            "scenario_ids": _normalize_evidence_scenario_ids(scenario_ids),
        }
    ).decode("utf-8")


def frontend_conversation_reply_payload(*, task: dict, store_commit: str, message_id: str) -> dict:
    """Locate a durable collaboration reply without copying any of its contents."""
    return {
        "schema_version": 1,
        "event_id": ids.ulid(),
        "type": FRONTEND_CONVERSATION_REPLY_EVENT,
        "task_id": task["id"],
        "revision": task["revision"],
        "store_commit": store_commit,
        "occurred_at": iso(),
        "message_id": message_id,
    }


def frontend_agent_question_payload(*, task: dict, store_commit: str, question_id: str) -> dict:
    """Locate a published native question without including any of its contents."""
    return {
        "schema_version": 1,
        "event_id": ids.ulid(),
        "type": FRONTEND_AGENT_QUESTION_EVENT,
        "task_id": task["id"],
        "revision": task["revision"],
        "attempt": task["attempt"],
        "store_commit": store_commit,
        "occurred_at": iso(),
        "question_id": question_id,
    }


def frontend_agent_question_dedup_key(*, task_id: str, question_id: str) -> str:
    return f"{FRONTEND_AGENT_QUESTION_EVENT}:{task_id}:{question_id}"


def _json_bytes(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def load_secret(config: NotificationConfig) -> bytes:
    value = os.environ.get(config.secret_env, "")
    secret = value.encode("utf-8")
    file_env = f"{config.secret_env}_FILE"
    secret_file = os.environ.get(file_env, "")
    if not secret and secret_file:
        try:
            # systemd credentials are files. Strip only the line ending commonly
            # introduced while provisioning a text secret; preserve all other bytes.
            secret = Path(secret_file).read_bytes().rstrip(b"\r\n")
        except OSError as exc:
            raise ConfigError(f"无法读取 {file_env} 指定的通知密钥文件: {exc}") from exc
    if not secret:
        # 没有环境变量时，回退到 config/local.yaml 里 secrets.*_file 指定的文件。
        # agent 拿不到面板进程的系统环境，统一从配置文件路径取。
        configured = secret_files.config_secret(getattr(config, "_app_config", None) or config, config.secret_env)
        secret = configured.encode("utf-8")
    if len(secret) < 32:
        raise ConfigError(f"{config.secret_env} 或 {file_env} 指定的密钥缺失或少于 32 字节")
    return secret


def _signature(secret: bytes, timestamp: str, body: bytes) -> str:
    digest = hmac.new(secret, timestamp.encode("ascii") + b"." + body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _validate_payload(payload: dict) -> None:
    if not isinstance(payload, dict):
        raise SchemaError("通知正文必须是 JSON 对象")
    base = {"schema_version", "event_id", "type", "task_id", "revision", "store_commit", "occurred_at"}
    event_type = payload.get("type")
    if event_type == "task.created":
        expected = base | {"reply_url"}
    elif event_type == "task.completed":
        expected = base | {"status", "observed_sha", "source_repo"}
    elif event_type == FRONTEND_EVIDENCE_EVENT:
        expected = base | {"observed_sha", "attempt", "scenario_ids"}
    elif event_type == FRONTEND_CONVERSATION_REPLY_EVENT:
        expected = base | {"message_id"}
    elif event_type == FRONTEND_AGENT_QUESTION_EVENT:
        expected = base | {"attempt", "question_id"}
    else:
        raise SchemaError(
            "通知 type 只允许 task.created/task.completed/"
            f"{FRONTEND_EVIDENCE_EVENT}/{FRONTEND_CONVERSATION_REPLY_EVENT}/{FRONTEND_AGENT_QUESTION_EVENT}"
        )
    unknown = set(payload) - expected
    if unknown:
        raise SchemaError(f"通知包含未知字段: {', '.join(sorted(unknown))}")
    if payload.get("schema_version") != 1:
        raise SchemaError("通知 schema_version 必须为 1")
    if not ids.is_ulid(payload.get("event_id")):
        raise SchemaError("通知 event_id 不是合法 ULID")
    if not ids.is_task_id(payload.get("task_id")):
        raise SchemaError("通知 task_id 格式非法")
    revision = payload.get("revision")
    if type(revision) is not int or revision < 1:
        raise SchemaError("通知 revision 必须为正整数")
    if not _SHA_RE.fullmatch(str(payload.get("store_commit", ""))):
        raise SchemaError("通知 store_commit 必须是完整小写 SHA")
    if not isinstance(payload.get("occurred_at"), str) or not payload["occurred_at"]:
        raise SchemaError("通知 occurred_at 缺失")
    if event_type == "task.created" and payload.get("reply_url"):
        _validate_event_url(payload["reply_url"], COMPLETE_PATH, "reply_url")
    if event_type == "task.completed":
        if payload.get("status") not in ("verified", "failed"):
            raise SchemaError("task.completed status 只允许 verified/failed")
        observed = payload.get("observed_sha")
        if observed is not None and not _SHA_RE.fullmatch(str(observed)):
            raise SchemaError("task.completed observed_sha 不是完整 SHA/null")
        repo = payload.get("source_repo")
        if not isinstance(repo, str) or "/" not in repo or len(repo) > 255:
            raise SchemaError("task.completed source_repo 非法")
    if event_type == FRONTEND_EVIDENCE_EVENT:
        if not _SHA_RE.fullmatch(str(payload.get("observed_sha", ""))):
            raise SchemaError("frontend evidence observed_sha 必须是完整小写 SHA")
        attempt = payload.get("attempt")
        if type(attempt) is not int or attempt < 0:
            raise SchemaError("frontend evidence attempt 必须是非负整数")
        scenario_ids = payload.get("scenario_ids")
        if not isinstance(scenario_ids, list) or not scenario_ids:
            raise SchemaError("frontend evidence scenario_ids 必须是非空列表")
        normalized = _normalize_evidence_scenario_ids(scenario_ids)
        if scenario_ids != normalized:
            raise SchemaError("frontend evidence scenario_ids 必须已排序且不重复")
        if len(scenario_ids) > 30:
            raise SchemaError("frontend evidence scenario_ids 最多 30 项")
    if event_type == FRONTEND_AGENT_QUESTION_EVENT:
        if type(payload["schema_version"]) is not int:
            raise SchemaError("frontend agent question schema_version 必须为整数")
        if not isinstance(payload["store_commit"], str):
            raise SchemaError("frontend agent question store_commit 必须是字符串")
        attempt = payload.get("attempt")
        if type(attempt) is not int or attempt < 1:
            raise SchemaError("frontend agent question attempt 必须为正整数")
        if not ids.is_ulid(payload.get("question_id")):
            raise SchemaError("frontend agent question question_id 必须是合法 ULID")
    if event_type in (FRONTEND_CONVERSATION_REPLY_EVENT, FRONTEND_AGENT_QUESTION_EVENT):
        if event_type == FRONTEND_CONVERSATION_REPLY_EVENT and not ids.is_ulid(payload.get("message_id")):
            raise SchemaError("frontend conversation reply message_id 必须是合法 ULID")
        occurred_at = payload["occurred_at"]
        try:
            valid_time = occurred_at == iso(parse(occurred_at))
        except (ValueError, OverflowError):
            valid_time = False
        if not valid_time:
            raise SchemaError(f"{event_type} occurred_at 必须是 RFC 3339 UTC 时间")


def _validate_secret_preflight(payload: dict) -> None:
    if not isinstance(payload, dict):
        raise SchemaError("密钥预检正文必须是 JSON 对象")
    expected = {
        "schema_version", "request_id", "task_id", "challenge", "occurred_at", "requirements"
    }
    unknown = set(payload) - expected
    if unknown:
        raise SchemaError(f"密钥预检包含未知字段: {', '.join(sorted(unknown))}")
    if payload.get("schema_version") != 2:
        raise SchemaError("密钥预检 schema_version 必须为 2")
    if not ids.is_ulid(payload.get("request_id")):
        raise SchemaError("密钥预检 request_id 不是合法 ULID")
    if not ids.is_task_id(payload.get("task_id")):
        raise SchemaError("密钥预检 task_id 非法")
    challenge = payload.get("challenge")
    if not isinstance(challenge, str) or not re.fullmatch(r"[0-9a-f]{64}", challenge):
        raise SchemaError("密钥预检 challenge 必须是 32 字节随机十六进制串")
    if not isinstance(payload.get("occurred_at"), str) or not payload["occurred_at"]:
        raise SchemaError("密钥预检 occurred_at 缺失")
    requirements = payload.get("requirements")
    if not isinstance(requirements, list) or not 1 <= len(requirements) <= 50:
        raise SchemaError("密钥预检 requirements 必须包含 1..50 项")
    seen: set[tuple[str, str]] = set()
    env_refs: dict[str, str] = {}
    for index, item in enumerate(requirements):
        try:
            normalized = secret_files.normalize_requirement(item, where=f"requirements[{index}]")
        except SchemaError:
            raise
        key = (normalized["ref"], normalized["env"])
        if key in seen:
            raise SchemaError(f"密钥预检 requirements[{index}] 重复")
        previous_ref = env_refs.get(normalized["env"])
        if previous_ref is not None and previous_ref != normalized["ref"]:
            raise SchemaError(
                f"密钥预检环境变量 {normalized['env']} 同时绑定不同 reference"
            )
        seen.add(key)
        env_refs[normalized["env"]] = normalized["ref"]


def _validate_secret_provision(payload: dict) -> None:
    expected = {"schema_version", "request_id", "task_id", "occurred_at", "secrets"}
    if not isinstance(payload, dict):
        raise SchemaError("密钥自动写入正文必须是 JSON 对象")
    unknown = set(payload) - expected
    if unknown:
        raise SchemaError(f"密钥自动写入包含未知字段: {', '.join(sorted(unknown))}")
    if payload.get("schema_version") != 2:
        raise SchemaError("密钥自动写入 schema_version 必须为 2")
    if not ids.is_ulid(payload.get("request_id")):
        raise SchemaError("密钥自动写入 request_id 不是合法 ULID")
    if not ids.is_task_id(payload.get("task_id")):
        raise SchemaError("密钥自动写入 task_id 非法")
    if not isinstance(payload.get("occurred_at"), str) or not payload["occurred_at"]:
        raise SchemaError("密钥自动写入 occurred_at 缺失")
    rows = payload.get("secrets")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 50:
        raise SchemaError("密钥自动写入 secrets 必须包含 1..50 项")
    seen: set[tuple[str, str]] = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or set(row) != {"ref", "env", "value"}:
            raise SchemaError(f"密钥自动写入 secrets[{index}] 结构非法")
        try:
            normalized = secret_files.normalize_requirement(
                {"ref": row["ref"], "env": row["env"], "same_value": True},
                where=f"secrets[{index}]",
            )
        except SchemaError:
            raise
        key = (normalized["ref"], normalized["env"])
        if key in seen:
            raise SchemaError(f"密钥自动写入 secrets[{index}] 重复")
        seen.add(key)
        if not isinstance(row["value"], str) or not row["value"]:
            raise SchemaError(f"密钥自动写入 secrets[{index}].value 必须是非空密文字符串")


def _preflight_url(config: NotificationConfig) -> str:
    explicit = config.preflight_url
    if explicit:
        _validate_event_url(explicit, SECRET_PREFLIGHT_PATH, "密钥预检 URL")
        return explicit
    if not config.url:
        raise ConfigError("任务需要验收密钥，但未配置 notifications.preflight_url 或 notifications.url")
    parts = urlsplit(config.url)
    derived = urlunsplit((parts.scheme, parts.netloc, SECRET_PREFLIGHT_PATH, "", ""))
    _validate_event_url(derived, SECRET_PREFLIGHT_PATH, "密钥预检 URL")
    return derived


def _provision_url(config: NotificationConfig) -> str:
    explicit = getattr(config, "provision_url", None)
    if explicit:
        _validate_event_url(explicit, SECRET_PROVISION_PATH, "密钥自动写入 URL")
        return explicit
    if not config.url:
        raise ConfigError("自动写入密钥但未配置 notifications.provision_url 或 notifications.url")
    parts = urlsplit(config.url)
    derived = urlunsplit((parts.scheme, parts.netloc, SECRET_PROVISION_PATH, "", ""))
    _validate_event_url(derived, SECRET_PROVISION_PATH, "密钥自动写入 URL")
    return derived


def _validate_event_url(url: str, expected_path: str, field: str = "url") -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise ConfigError(f"{field} 必须是无账号密码的 http/https URL")
    if parts.path != expected_path or parts.query or parts.fragment:
        raise ConfigError(f"{field} 路径必须精确为 {expected_path}")


def _validate_deployment_check(payload: dict) -> None:
    if not isinstance(payload, dict):
        raise SchemaError("部署检查正文必须是 JSON 对象")
    expected = {"schema_version", "request_id", "task_id", "target_sha", "observed_sha", "occurred_at"}
    unknown = set(payload) - expected
    if unknown:
        raise SchemaError(f"部署检查包含未知字段: {', '.join(sorted(unknown))}")
    if payload.get("schema_version") != 1:
        raise SchemaError("部署检查 schema_version 必须为 1")
    if not ids.is_ulid(payload.get("request_id")):
        raise SchemaError("部署检查 request_id 不是合法 ULID")
    if not ids.is_task_id(payload.get("task_id")):
        raise SchemaError("部署检查 task_id 非法")
    for field in ("target_sha", "observed_sha"):
        if not _FULL_SHA_RE.fullmatch(str(payload.get(field, ""))):
            raise SchemaError(f"部署检查 {field} 必须是完整小写 SHA")
    if not isinstance(payload.get("occurred_at"), str) or not payload["occurred_at"]:
        raise SchemaError("部署检查 occurred_at 缺失")


def _deployment_check_url(config: NotificationConfig) -> str:
    explicit = config.deployment_check_url
    if explicit:
        _validate_event_url(explicit, DEPLOYMENT_CHECK_PATH, "部署提交图检查 URL")
        return explicit
    if not config.url:
        raise ConfigError("未配置 notifications.deployment_check_url 或 notifications.url")
    parts = urlsplit(config.url)
    derived = urlunsplit((parts.scheme, parts.netloc, DEPLOYMENT_CHECK_PATH, "", ""))
    _validate_event_url(derived, DEPLOYMENT_CHECK_PATH, "部署提交图检查 URL")
    return derived


class _UnavailableError(ExecutionError):
    """本机服务暂时不能执行按需检查；与鉴权失败的 401 区分。"""


def _remote_error(code: int, raw: bytes, *, action: str) -> str:
    detail = raw[:1000].decode("utf-8", errors="replace").strip()
    error = ""
    try:
        parsed = json.loads(detail)
        if isinstance(parsed, dict):
            error = str(parsed.get("error") or "")
            reason = str(parsed.get("reason") or parsed.get("message") or "")
            if code == 503 and error == "deployment_check_unavailable":
                return f"{action}不可用（HTTP 503）：{reason or '后端进程未启用部署提交图检查'}"
            detail = reason or error or detail
    except json.JSONDecodeError:
        pass
    if code in (401, 403):
        return f"{action}鉴权失败（HTTP {code}）：{detail[:300] or '签名、来源或时间戳未通过'}"
    if code == 429:
        return f"{action}正忙（HTTP 429）：{detail[:300]}"
    return f"{action}返回 HTTP {code}：{detail[:300]}"


def _check_state(payload: object, request_id: str, task_id: str) -> dict | None:
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        return None
    if payload.get("request_id") != request_id or payload.get("task_id") != task_id:
        return None
    state = payload.get("state")
    if state not in ("queued", "running", "completed", "unknown"):
        return None
    if state == "completed":
        result = payload.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("status"), str):
            return None
        if result.get("request_id") != request_id or result.get("task_id") != task_id:
            return None
    return payload


def request_deployment_check(
    root: str | Path,
    config: NotificationConfig,
    *,
    task_id: str,
    target_sha: str,
    observed_sha: str,
    clock=time.monotonic,
    sleep=time.sleep,
) -> dict:
    """请后端用它可以读取的提交图按需判断；不向局域网发送仓库路径或命令。

    请求与状态查询都签名。成功入队后轮询到完成、明确的不可用状态或超时；
    网络、配置及协议问题折叠为 status=unavailable/timeout，交由调用方决定
    是否退回自己的只读检查，不把诊断逻辑变成 deliver 的崩溃点。
    """
    try:
        secret = load_secret(config)
        check_url = _deployment_check_url(config)
    except (ConfigError, ExecutionError, SchemaError) as exc:
        return {"status": "unavailable", "reason": f"后端部署提交图检查未配置：{exc.message}"}
    request_id = ids.ulid()
    payload = {
        "schema_version": 1,
        "request_id": request_id,
        "task_id": task_id,
        "target_sha": target_sha,
        "observed_sha": observed_sha,
        "occurred_at": iso(),
    }
    body = _json_bytes(payload)
    timestamp = str(int(time.time()))
    request = Request(check_url, data=body, method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("X-Handoff-Request-ID", request_id)
    request.add_header("X-Handoff-Timestamp", timestamp)
    request.add_header("X-Handoff-Signature", _signature(secret, timestamp, body))
    opener = build_opener(ProxyHandler({}), _NoRedirect)
    action = "后端部署提交图检查"
    try:
        try:
            with opener.open(request, timeout=config.request_timeout_seconds) as response:
                status = response.status
                raw = response.read(MAX_BODY_BYTES + 1)
        except HTTPError as exc:
            return {"status": "unavailable", "reason": _remote_error(exc.code, exc.read(MAX_BODY_BYTES + 1), action=action)}
        except (URLError, OSError, TimeoutError) as exc:
            return {"status": "unavailable", "reason": f"无法连接{action}端点: {exc}"}
        if status not in (200, 202):
            return {"status": "unavailable", "reason": f"{action}返回 HTTP {status}"}
        if len(raw) > MAX_BODY_BYTES:
            return {"status": "unavailable", "reason": f"{action}响应过大"}
        try:
            accepted = _check_state(json.loads(raw.decode("utf-8")), request_id, task_id)
        except (UnicodeError, json.JSONDecodeError):
            accepted = None
        if accepted is None:
            return {"status": "unavailable", "reason": f"{action}响应协议不匹配"}
        if accepted["state"] == "completed":
            return dict(accepted["result"])

        result_url = check_url.removesuffix(DEPLOYMENT_CHECK_PATH) + DEPLOYMENT_CHECK_RESULT_PATH
        deadline = clock() + max(0.05, float(config.deployment_check_timeout_seconds))
        last_error = "后端检查仍在排队或执行"
        while True:
            query = urlencode({"request_id": request_id})
            poll_timestamp = str(int(time.time()))
            signed_id = request_id.encode("ascii")
            poll = Request(result_url + "?" + query, method="GET")
            poll.add_header("X-Handoff-Timestamp", poll_timestamp)
            poll.add_header("X-Handoff-Signature", _signature(secret, poll_timestamp, signed_id))
            transient = False
            try:
                with opener.open(poll, timeout=config.request_timeout_seconds) as response:
                    poll_status = response.status
                    poll_raw = response.read(MAX_BODY_BYTES + 1)
                if poll_status != 200:
                    transient = True
                    last_error = f"{action}结果端点返回 HTTP {poll_status}"
                elif len(poll_raw) > MAX_BODY_BYTES:
                    return {"status": "unavailable", "reason": f"{action}结果响应过大"}
                else:
                    snapshot = _check_state(json.loads(poll_raw.decode("utf-8")), request_id, task_id)
                    if snapshot is None:
                        return {"status": "unavailable", "reason": f"{action}结果响应协议不匹配"}
                    if snapshot["state"] == "completed":
                        return dict(snapshot["result"])
                    if snapshot["state"] == "unknown":
                        return {"status": "unavailable", "reason": "后端已没有该检查任务（可能已重启或任务过期）"}
            except HTTPError as exc:
                if exc.code in (400, 401, 403):
                    return {"status": "unavailable", "reason": _remote_error(exc.code, exc.read(MAX_BODY_BYTES + 1), action=action)}
                transient = True
                last_error = _remote_error(exc.code, exc.read(MAX_BODY_BYTES + 1), action=action)
            except (URLError, OSError, TimeoutError) as exc:
                transient = True
                last_error = f"查询{action}结果失败: {exc}"
            except (UnicodeError, json.JSONDecodeError):
                transient = True
                last_error = f"{action}结果不是合法 JSON"
            remaining = deadline - clock()
            if remaining <= 0:
                return {
                    "status": "timeout",
                    "request_id": request_id,
                    "task_id": task_id,
                    "reason": f"等待{action}超时：{last_error}" if transient else f"等待{action}超时",
                }
            sleep(min(0.2, remaining))
    except Exception as exc:  # 按需诊断的故障不能中断已经正常进行的部署验收。
        return {"status": "unavailable", "reason": f"{action}客户端异常：{type(exc).__name__}: {exc}"}


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    # 先设 busy_timeout 再转 WAL：journal_mode 转换本身要拿写锁，16 个进程同时
    # 首次打开（面板 + notifier + CLI 并发）时必须能排队等待。PRAGMA 会返回结果行，
    # 游标不消费语句就不复位，会一直握着锁——Windows 上实测表现为 database is locked。
    conn.execute("PRAGMA busy_timeout=30000").fetchall()
    _enable_wal(conn)
    return conn


def _enable_wal(conn: sqlite3.Connection) -> None:
    """尽力把日志模式切到 WAL；切换失败不致命，保持原模式照样能正确工作。

    rollback-journal → WAL 的转换要求独占访问，而 SQLite 在这条路径上与他人
    争用时直接抛 SQLITE_BUSY，根本不进 busy_timeout 重试（Windows 实测）。
    因此这里自旋退避：赢家完成转换后，输家的下一次尝试看到已是 WAL，
    PRAGMA 变成无锁读，必然成功。WAL 只是性能优化，下个进程还会再试。
    """
    for delay in (0.0, 0.05, 0.15, 0.3):
        if delay:
            time.sleep(delay)
        try:
            conn.execute("PRAGMA journal_mode=WAL").fetchall()
            return
        except sqlite3.OperationalError:
            continue


def _question_delivery_deadline(deadline_at: str | None, now: float) -> float:
    if deadline_at is None:
        return now + _LEGACY_QUESTION_WINDOW_SECONDS
    if not isinstance(deadline_at, str):
        raise SchemaError("原生提问通知截止时间必须是时间戳")
    return parse(deadline_at).timestamp()


class Outbox:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        with _connect(self.path) as conn:
            # 旧库补列与建唯一索引必须是一个串行迁移。否则两个进程可能同时
            # 看到缺列，后取得锁的一方执行 ALTER 时会报 duplicate column name。
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS outbox (
                    event_id TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at REAL NOT NULL,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    delivered_at TEXT
                )
                """
            )
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(outbox)")}
            if "dedup_key" not in columns:
                conn.execute("ALTER TABLE outbox ADD COLUMN dedup_key TEXT")
            if "deadline_at" not in columns:
                conn.execute("ALTER TABLE outbox ADD COLUMN deadline_at REAL")
                # Older locators have no original deadline; bound their lifetime by
                # the enqueue time. The payload type marker is from canonical JSON.
                conn.execute(
                    "UPDATE outbox SET deadline_at=COALESCE(strftime('%s', created_at) + ?, 0) "
                    "WHERE delivered_at IS NULL AND instr(payload, ?) > 0",
                    (_LEGACY_QUESTION_WINDOW_SECONDS, f'"type":"{FRONTEND_AGENT_QUESTION_EVENT}"'),
                )
            if "studio_admitted" not in columns:
                conn.execute("ALTER TABLE outbox ADD COLUMN studio_admitted INTEGER NOT NULL DEFAULT 0")
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS outbox_dedup_key "
                "ON outbox(dedup_key) WHERE dedup_key IS NOT NULL"
            )

    def enqueue(self, payload: dict, url: str) -> bool:
        _validate_payload(payload)
        now = time.time()
        deadline = (
            _question_delivery_deadline(None, now) if payload["type"] == FRONTEND_AGENT_QUESTION_EVENT else None
        )
        with _connect(self.path) as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO outbox
                    (event_id, url, payload, next_attempt_at, created_at, deadline_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (payload["event_id"], url, _json_bytes(payload).decode("utf-8"), now, iso(), deadline),
            )
        return cur.rowcount == 1

    def enqueue_unique(
        self, payload: dict, url: str, *, dedup_key: str, deadline_at: str | None = None,
    ) -> tuple[str, bool]:
        """Atomically record one semantic event; a failed insert leaves no claim."""
        _validate_payload(payload)
        if not isinstance(dedup_key, str) or not dedup_key or len(dedup_key) > 4096:
            raise SchemaError("通知 dedup_key 非法")
        now = time.time()
        deadline = (
            _question_delivery_deadline(deadline_at, now) if payload["type"] == FRONTEND_AGENT_QUESTION_EVENT else None
        )
        with _connect(self.path) as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO outbox
                    (event_id, url, payload, next_attempt_at, created_at, dedup_key, deadline_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload["event_id"],
                    url,
                    _json_bytes(payload).decode("utf-8"),
                    now,
                    iso(),
                    dedup_key,
                    deadline,
                ),
            )
            row = conn.execute(
                "SELECT event_id FROM outbox WHERE dedup_key=?", (dedup_key,)
            ).fetchone()
        if row is None:
            raise ExecutionError("通知入队未持久化")
        return str(row["event_id"]), cur.rowcount == 1

    def due(
        self, *, limit: int = 20, event_id: str | None = None, watermark: str | None = None,
    ) -> list[sqlite3.Row]:
        now = time.time()
        sql = (
            "SELECT * FROM outbox WHERE delivered_at IS NULL AND next_attempt_at <= ? "
            "AND (deadline_at IS NULL OR deadline_at > ?)"
        )
        params: list[object] = [now, now]
        if event_id:
            sql += " AND event_id = ?"
            params.append(event_id)
        if watermark is not None:
            # An admitted delivery remains eligible after Studio advances its watermark.
            # Time-limited questions always use their own deadline instead.
            sql += " AND (deadline_at IS NOT NULL OR studio_admitted = 1 OR created_at >= ?)"
            params.append(iso(parse(watermark)))
        sql += " ORDER BY next_attempt_at, created_at LIMIT ?"
        params.append(limit)
        with _connect(self.path) as conn:
            return list(conn.execute(sql, params))

    def admit_studio_through(self, watermark: str, through: str) -> None:
        """Keep eligible Studio deliveries retryable before moving its history cutoff."""
        with _connect(self.path) as conn:
            conn.execute(
                "UPDATE outbox SET studio_admitted = 1 WHERE delivered_at IS NULL "
                "AND deadline_at IS NULL AND studio_admitted = 0 AND created_at BETWEEN ? AND ?",
                (iso(parse(watermark)), iso(parse(through))),
            )

    def stale_due_count(self, watermark: str) -> int:
        with _connect(self.path) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM outbox WHERE delivered_at IS NULL AND next_attempt_at <= ? "
                "AND deadline_at IS NULL AND studio_admitted = 0 AND created_at < ?",
                (time.time(), iso(parse(watermark))),
            ).fetchone()
        return int(row[0])

    def delivered(self, event_id: str) -> None:
        with _connect(self.path) as conn:
            conn.execute(
                "UPDATE outbox SET delivered_at=?, last_error=NULL WHERE event_id=?",
                (iso(), event_id),
            )

    def failed(self, event_id: str, *, error: str, delay: float) -> None:
        with _connect(self.path) as conn:
            conn.execute(
                """
                UPDATE outbox
                SET attempts=attempts+1, next_attempt_at=?, last_error=?
                WHERE event_id=? AND delivered_at IS NULL
                """,
                (time.time() + delay, error[:1000], event_id),
            )

    def status(self, event_id: str) -> dict | None:
        with _connect(self.path) as conn:
            row = conn.execute("SELECT * FROM outbox WHERE event_id=?", (event_id,)).fetchone()
        return dict(row) if row else None

    def last_payload(self, task_id: str, event_type: str) -> dict | None:
        """找该任务最近一次某类通知的原始正文与目标 URL。

        重发必须复用当年真正发出去的 revision / store_commit / status：
        前端恢复会话时会核对这些值，现场重新拼很容易拼出对不上的内容。
        """
        with _connect(self.path) as conn:
            rows = conn.execute(
                "SELECT payload, url FROM outbox ORDER BY created_at DESC, rowid DESC"
            ).fetchall()
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (json.JSONDecodeError, TypeError):
                continue
            if payload.get("task_id") == task_id and payload.get("type") == event_type:
                return {"payload": payload, "url": str(row["url"])}
        return None

    def pending_count(self) -> int:
        with _connect(self.path) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM outbox WHERE delivered_at IS NULL "
                "AND (deadline_at IS NULL OR deadline_at > ?)",
                (time.time(),),
            ).fetchone()
        return int(row["n"])

    def delete_tasks(self, task_ids: list[str]) -> int:
        """删除指定任务的本地唤醒记录；Git 任务删除后不能再补发旧通知。"""
        wanted = set(task_ids)
        if not wanted:
            return 0
        with _connect(self.path) as conn:
            rows = conn.execute("SELECT event_id, payload FROM outbox").fetchall()
            event_ids = []
            for row in rows:
                try:
                    payload = json.loads(row["payload"])
                except (json.JSONDecodeError, TypeError):
                    continue
                if payload.get("task_id") in wanted:
                    event_ids.append((row["event_id"],))
            if event_ids:
                conn.executemany("DELETE FROM outbox WHERE event_id=?", event_ids)
        return len(event_ids)


class Notifier:
    def __init__(self, root: str | Path, config: NotificationConfig):
        self.config = config
        self.outbox = Outbox(config.outbox_path(Path(root)))

    def enqueue(self, payload: dict, *, url: str | None = None) -> str:
        target = url or self.config.url
        if not target:
            raise ConfigError("通知目标 URL 未配置")
        expected_path = WAKE_PATH if payload.get("type") == "task.created" else COMPLETE_PATH
        _validate_event_url(target, expected_path, "通知目标 URL")
        self.outbox.enqueue(payload, target)
        return payload["event_id"]

    def enqueue_once(
        self, payload: dict, *, url: str | None = None, dedup_key: str, deadline_at: str | None = None,
    ) -> tuple[str, bool]:
        target = url or self.config.url
        if not target:
            raise ConfigError("通知目标 URL 未配置")
        expected_path = WAKE_PATH if payload.get("type") == "task.created" else COMPLETE_PATH
        _validate_event_url(target, expected_path, "通知目标 URL")
        if deadline_at is None:
            return self.outbox.enqueue_unique(payload, target, dedup_key=dedup_key)
        return self.outbox.enqueue_unique(payload, target, dedup_key=dedup_key, deadline_at=deadline_at)

    def send_due(self, *, limit: int = 20, event_id: str | None = None) -> dict:
        secret = load_secret(self.config)
        sent = 0
        failed = 0
        errors: list[dict] = []
        for row in self.outbox.due(limit=limit, event_id=event_id):
            deadline = row["deadline_at"]
            if deadline is not None and deadline <= time.time():
                continue  # A preceding send may have used up this question's window.
            try:
                self._send(row, secret)
                self.outbox.delivered(row["event_id"])
                sent += 1
            except ExecutionError as exc:
                attempts = int(row["attempts"])
                delay = min(
                    self.config.retry_initial_seconds * (2**attempts),
                    self.config.retry_max_seconds,
                )
                if deadline is not None:
                    delay = min(delay, _QUESTION_RETRY_MAX_SECONDS, max(0, deadline - time.time()))
                self.outbox.failed(row["event_id"], error=exc.message, delay=delay)
                failed += 1
                errors.append({"event_id": row["event_id"], "error": exc.message, "retry_in_seconds": delay})
        return {"sent": sent, "failed": failed, "pending": self.outbox.pending_count(), "errors": errors}

    def run_forever(self, *, interval_seconds: float = 1, logger=print) -> None:
        logger(f"notifier 启动，目标 {self.config.url}")
        while True:
            result = self.send_due()
            if result["sent"] or result["failed"]:
                logger(json.dumps(result, ensure_ascii=False))
            time.sleep(max(0.1, interval_seconds))

    def _send(self, row: sqlite3.Row, secret: bytes) -> None:
        body = row["payload"].encode("utf-8")
        timestamp = str(int(time.time()))
        request = Request(row["url"], data=body, method="POST")
        request.add_header("Content-Type", "application/json")
        request.add_header("X-Handoff-Event-ID", row["event_id"])
        request.add_header("X-Handoff-Timestamp", timestamp)
        request.add_header("X-Handoff-Signature", _signature(secret, timestamp, body))
        # 通知目标是局域网直连地址，绝不能走环境变量里的 HTTP_PROXY：
        # 沙箱/终端注入的代理根本路由不到 192.168.x.x，会伪装成
        # "<urlopen error timed out>" 把真正的连通性问题烧成 5 分钟退避。
        opener = build_opener(ProxyHandler({}), _NoRedirect)
        timeout = self.config.request_timeout_seconds
        if row["deadline_at"] is not None:
            timeout = min(timeout, row["deadline_at"] - time.time())
            if timeout <= 0:
                raise ExecutionError("原生提问通知已过期")
        try:
            with opener.open(request, timeout=timeout) as response:
                if response.status not in (200, 202):
                    raise ExecutionError(f"通知端返回 HTTP {response.status}")
        except HTTPError as exc:
            raw = exc.read(500).decode("utf-8", errors="replace") if hasattr(exc, "read") else ""
            raise ExecutionError(f"通知端返回 HTTP {exc.code}: {raw}") from exc
        except (URLError, OSError, TimeoutError) as exc:
            raise ExecutionError(f"通知发送失败: {exc}") from exc


def preflight_secrets(
    root: str | Path,
    config: NotificationConfig,
    requirements: list[dict],
    *,
    task_id: str | None = None,
) -> dict:
    """同步确认前后端都可解析密钥，并按需验证值相同；失败时不允许 create。"""
    if not requirements:
        return {"status": "not_required", "checked": []}
    if not ids.is_task_id(task_id):
        raise ConfigError("密钥预检缺少合法的 task_id")
    app_config = getattr(config, "_app_config", None)
    if app_config is None:
        raise ConfigError("密钥预检缺少应用配置")

    normalized = [
        secret_files.normalize_requirement_for_config(
            item, app_config, where=f"required_secrets[{index}]"
        )
        for index, item in enumerate(requirements)
    ]
    for index, item in enumerate(normalized):
        if not secret_files.preflight_allowed(app_config, item["ref"], item["env"]):
            raise SchemaError(
                f"required_secrets[{index}]: {item['env']} → {item['ref']} 未在本机授权"
            )
    local_values = secret_files.secret_env(
        app_config, normalized, task_id=task_id, materialize=True
    )
    request_id = ids.ulid()
    challenge = token_secrets.token_hex(32)
    payload = {
        "schema_version": 2,
        "request_id": request_id,
        "task_id": task_id,
        "challenge": challenge,
        "occurred_at": iso(),
        "requirements": normalized,
    }
    body = _json_bytes(payload)
    timestamp = str(int(time.time()))
    control_secret = load_secret(config)
    url = _preflight_url(config)
    request = Request(url, data=body, method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("X-Handoff-Request-ID", request_id)
    request.add_header("X-Handoff-Timestamp", timestamp)
    request.add_header("X-Handoff-Signature", _signature(control_secret, timestamp, body))
    opener = build_opener(ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(request, timeout=config.request_timeout_seconds) as response:
            raw = response.read(MAX_BODY_BYTES + 1)
            status = response.status
            response_headers = response.headers
    except HTTPError as exc:
        raw_error = exc.read(500).decode("utf-8", errors="replace") if hasattr(exc, "read") else ""
        raise ExecutionError(f"后端密钥预检返回 HTTP {exc.code}: {raw_error}") from exc
    except (URLError, OSError, TimeoutError) as exc:
        raise ExecutionError(f"无法连接后端密钥预检端点: {exc}") from exc
    if status != 200:
        raise ExecutionError(f"后端密钥预检返回 HTTP {status}")
    if len(raw) > MAX_BODY_BYTES:
        raise ExecutionError("后端密钥预检响应过大")

    response_timestamp = response_headers.get("X-Handoff-Timestamp", "")
    response_signature = response_headers.get("X-Handoff-Signature", "")
    response_request_id = response_headers.get("X-Handoff-Request-ID", "")
    try:
        sent_at = int(response_timestamp)
    except ValueError as exc:
        raise ExecutionError("后端密钥预检响应时间戳非法") from exc
    if abs(int(time.time()) - sent_at) > config.max_skew_seconds:
        raise ExecutionError("后端密钥预检响应已过期")
    expected_signature = _signature(control_secret, response_timestamp, raw)
    if not hmac.compare_digest(response_signature, expected_signature):
        raise ExecutionError("后端密钥预检响应签名无效")
    if response_request_id != request_id:
        raise ExecutionError("后端密钥预检响应 request_id 不匹配")
    try:
        result = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ExecutionError("后端密钥预检响应不是合法 JSON") from exc
    if (
        not isinstance(result, dict)
        or result.get("schema_version") != 2
        or result.get("request_id") != request_id
        or result.get("task_id") != task_id
    ):
        raise ExecutionError("后端密钥预检响应协议不匹配")
    rows = result.get("results")
    if not isinstance(rows, list):
        raise ExecutionError("后端密钥预检响应缺少 results")
    by_key: dict[tuple[str, str], dict] = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"ref", "env", "present", "proof"}:
            raise ExecutionError("后端密钥预检响应 result 结构非法")
        key = (row.get("ref"), row.get("env"))
        if key in by_key or type(row.get("present")) is not bool:
            raise ExecutionError("后端密钥预检响应包含重复或非法 result")
        proof_value = row.get("proof")
        if proof_value is not None and not isinstance(proof_value, str):
            raise ExecutionError("后端密钥预检响应 proof 非法")
        by_key[key] = row

    missing: list[str] = []
    mismatched: list[str] = []
    for requirement in normalized:
        key = (requirement["ref"], requirement["env"])
        row = by_key.get(key)
        label = f"{requirement['ref']} → {requirement['env']}"
        if row is None or not row["present"]:
            missing.append(label)
            continue
        if requirement["same_value"]:
            expected_proof = secret_files.proof(
                local_values[requirement["env"]],
                control_secret=control_secret,
                request_id=request_id,
                challenge=challenge,
                task_id=task_id,
                ref=requirement["ref"],
                env=requirement["env"],
            )
            if not row["proof"] or not hmac.compare_digest(row["proof"], expected_proof):
                mismatched.append(label)
    unexpected = set(by_key) - {(item["ref"], item["env"]) for item in normalized}
    if unexpected:
        raise ExecutionError("后端密钥预检响应包含未请求的 reference")
    problems: list[str] = []
    if missing:
        problems.append("后端缺少: " + ", ".join(missing))
    if mismatched:
        problems.append("前后端值不一致: " + ", ".join(mismatched))
    if problems:
        raise ExecutionError("密钥预检失败；" + "；".join(problems))
    return {
        "status": "passed",
        "request_id": request_id,
        "task_id": task_id,
        "checked": [
            {"ref": item["ref"], "env": item["env"], "same_value": item["same_value"]}
            for item in normalized
        ],
    }


def provision_secrets(
    root: str | Path,
    config: NotificationConfig,
    requirements: list[dict],
    *,
    task_id: str | None = None,
) -> dict:
    """把本机密钥值经已签名 LAN 通道加密推送给后端，让后端自动写入本机文件。

    仅在发起端 secrets.provision_push 打开时由 create 调用。请求体只含密文，
    明文不会进入任务单、Git、日志或预检响应。后端未开启 provision_enabled、
    未授权 ref 或协议/签名错误都会 fail closed。
    """
    if not requirements:
        return {"status": "not_required", "written": []}
    if not ids.is_task_id(task_id):
        raise ConfigError("密钥自动写入缺少合法的 task_id")
    app_config = getattr(config, "_app_config", None)
    if app_config is None:
        raise ConfigError("密钥自动写入缺少应用配置")
    control_secret = load_secret(config)
    normalized = [
        secret_files.normalize_requirement_for_config(
            item, app_config, where=f"required_secrets[{index}]"
        )
        for index, item in enumerate(requirements)
    ]
    local_values = secret_files.secret_env(
        app_config, normalized, task_id=task_id, materialize=True
    )
    request_id = ids.ulid()
    rows = []
    for item in normalized:
        rows.append({
            "ref": item["ref"],
            "env": item["env"],
            "value": secret_files.encrypt_provision_value(
                local_values[item["env"]], control_secret=control_secret
            ),
        })
    payload = {
        "schema_version": 2,
        "request_id": request_id,
        "task_id": task_id,
        "occurred_at": iso(),
        "secrets": rows,
    }
    body = _json_bytes(payload)
    timestamp = str(int(time.time()))
    request = Request(_provision_url(config), data=body, method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("X-Handoff-Request-ID", request_id)
    request.add_header("X-Handoff-Timestamp", timestamp)
    request.add_header("X-Handoff-Signature", _signature(control_secret, timestamp, body))
    opener = build_opener(ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(request, timeout=config.request_timeout_seconds) as response:
            raw = response.read(MAX_BODY_BYTES + 1)
            status = response.status
            response_headers = response.headers
    except HTTPError as exc:
        raw_error = exc.read(500).decode("utf-8", errors="replace") if hasattr(exc, "read") else ""
        raise ExecutionError(f"后端密钥自动写入返回 HTTP {exc.code}: {raw_error}") from exc
    except (URLError, OSError, TimeoutError) as exc:
        raise ExecutionError(f"无法连接后端密钥自动写入端点: {exc}") from exc
    if status != 200:
        raise ExecutionError(f"后端密钥自动写入返回 HTTP {status}")
    if len(raw) > MAX_BODY_BYTES:
        raise ExecutionError("后端密钥自动写入响应过大")

    response_timestamp = response_headers.get("X-Handoff-Timestamp", "")
    response_signature = response_headers.get("X-Handoff-Signature", "")
    response_request_id = response_headers.get("X-Handoff-Request-ID", "")
    try:
        sent_at = int(response_timestamp)
    except ValueError as exc:
        raise ExecutionError("后端密钥自动写入响应时间戳非法") from exc
    if abs(int(time.time()) - sent_at) > config.max_skew_seconds:
        raise ExecutionError("后端密钥自动写入响应已过期")
    if not hmac.compare_digest(
        response_signature, _signature(control_secret, response_timestamp, raw)
    ):
        raise ExecutionError("后端密钥自动写入响应签名无效")
    if response_request_id != request_id:
        raise ExecutionError("后端密钥自动写入响应 request_id 不匹配")
    try:
        result = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ExecutionError("后端密钥自动写入响应不是合法 JSON") from exc
    if (
        not isinstance(result, dict)
        or result.get("schema_version") != 2
        or result.get("task_id") != task_id
    ):
        raise ExecutionError("后端密钥自动写入响应协议不匹配")
    if result.get("request_id") != request_id or result.get("status") != "written":
        raise ExecutionError("后端密钥自动写入响应状态非法")
    written = result.get("written")
    if not isinstance(written, list) or any(not isinstance(item, str) for item in written):
        raise ExecutionError("后端密钥自动写入响应 written 非法")
    expected_refs = {item["ref"] for item in normalized}
    if set(written) != expected_refs:
        raise ExecutionError("后端密钥自动写入响应包含未请求的 reference")
    return {
        "status": "written",
        "request_id": request_id,
        "task_id": task_id,
        "written": written,
    }


class Inbox:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        with _connect(self.path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS inbox (
                    event_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    store_commit TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    client_ip TEXT NOT NULL,
                    received_at TEXT NOT NULL
                    ,event_type TEXT
                    ,reply_url TEXT
                )
                """
            )
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(inbox)")}
            if "event_type" not in columns:
                conn.execute("ALTER TABLE inbox ADD COLUMN event_type TEXT")
            if "reply_url" not in columns:
                conn.execute("ALTER TABLE inbox ADD COLUMN reply_url TEXT")

    def record(self, payload: dict, *, body: bytes, client_ip: str) -> bool:
        digest = hashlib.sha256(body).hexdigest()
        with _connect(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT payload_sha256 FROM inbox WHERE event_id=?", (payload["event_id"],)
            ).fetchone()
            if existing:
                if existing["payload_sha256"] != digest:
                    raise SchemaError("相同 event_id 的通知正文不一致")
                return False
            conn.execute(
                """
                INSERT INTO inbox
                    (event_id, task_id, revision, store_commit, payload_sha256, client_ip, received_at,
                     event_type, reply_url)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload["event_id"],
                    payload["task_id"],
                    payload["revision"],
                    payload["store_commit"],
                    digest,
                    client_ip,
                    iso(),
                    payload["type"],
                    payload.get("reply_url"),
                ),
            )
        return True

    def count(self) -> int:
        with _connect(self.path) as conn:
            return int(conn.execute("SELECT COUNT(*) FROM inbox").fetchone()[0])

    def completion_url(self, task_id: str) -> str | None:
        with _connect(self.path) as conn:
            row = conn.execute(
                """
                SELECT reply_url FROM inbox
                WHERE task_id=? AND event_type='task.created' AND reply_url IS NOT NULL
                ORDER BY received_at DESC LIMIT 1
                """,
                (task_id,),
            ).fetchone()
        return str(row["reply_url"]) if row else None

    def original_creation_receipt(self, task_id: str) -> dict | None:
        """Return the first signed creation receipt, including an explicit no-route."""
        with _connect(self.path) as conn:
            row = conn.execute(
                """
                SELECT reply_url FROM inbox
                WHERE task_id=? AND event_type='task.created' AND revision=1
                ORDER BY rowid LIMIT 1
                """,
                (task_id,),
            ).fetchone()
        return dict(row) if row is not None else None


class _WakeThreadingHTTPServer(ThreadingHTTPServer):
    """socketserver 默认 backlog=5，高负载下握手完成但未 accept 的连接会被
    Windows 直接 RST（客户端报 10053），加大监听队列兜底。"""

    daemon_threads = True
    request_queue_size = 128


@dataclass
class WakeServer:
    root: Path
    config: NotificationConfig
    wake_event: threading.Event | None = None
    on_event: Callable[[dict], None] | None = None
    on_deployment_check: Callable[[dict], dict] | None = None

    def __post_init__(self):
        self._secret = load_secret(self.config)
        self._allowed = tuple(ipaddress.ip_network(item, strict=False) for item in self.config.allowed_cidrs)
        self.inbox = Inbox(self.config.inbox_path(self.root))
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._preflight_lock = threading.Lock()
        # request_id -> (expires_monotonic, request_body_sha256, response)
        self._preflight_receipts: dict[str, tuple[float, str, dict]] = {}
        self._deployment_lock = threading.Lock()
        # request_id -> 入队正文、执行状态及最多保留到过期的已完成结果。
        self._deployment_jobs: dict[str, dict] = {}

    def start(self, host: str | None = None, port: int | None = None) -> tuple[str, int]:
        host = host if host is not None else self.config.listen_host
        port = port if port is not None else self.config.listen_port
        if not 0 <= port <= 65535:
            raise ConfigError("通知监听端口必须在 0..65535")
        if not _is_loopback_host(host) and not self._allowed:
            raise ConfigError("局域网监听必须配置 notifications.allowed_cidrs，禁止对所有来源开放")

        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                parts = urlsplit(self.path)
                if parts.path == "/healthz" and not parts.query:
                    self._reply(200, {"ok": True})
                    return
                if parts.path != DEPLOYMENT_CHECK_RESULT_PATH:
                    self._reply(404, {"ok": False, "error": "not_found"})
                    return
                try:
                    query = parse_qs(parts.query, strict_parsing=True, keep_blank_values=True)
                    request_ids = query.get("request_id", [])
                    if set(query) != {"request_id"} or len(request_ids) != 1:
                        raise SchemaError("部署检查结果查询必须且只能包含 request_id")
                    result = owner._deployment_check_status(
                        request_ids[0],
                        timestamp=self.headers.get("X-Handoff-Timestamp", ""),
                        signature=self.headers.get("X-Handoff-Signature", ""),
                        client_ip=self.client_address[0],
                    )
                    self._reply(200, result)
                except _UnavailableError as exc:
                    self._reply(503, {"ok": False, "error": "deployment_check_unavailable", "reason": exc.message})
                except ExecutionError as exc:
                    self._reply(401, {"ok": False, "error": "unauthorized", "reason": exc.message})
                except SchemaError as exc:
                    self._reply(400, {"ok": False, "error": "invalid_request", "reason": exc.message})

            def do_POST(self):  # noqa: N802
                if self.path not in (
                    WAKE_PATH, COMPLETE_PATH, SECRET_PREFLIGHT_PATH, SECRET_PROVISION_PATH, DEPLOYMENT_CHECK_PATH
                ):
                    self._reply(404, {"ok": False, "error": "not_found"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "-1"))
                    if length < 0 or length > MAX_BODY_BYTES:
                        raise SchemaError("通知正文长度非法")
                    body = self.rfile.read(length)
                    if self.path == DEPLOYMENT_CHECK_PATH:
                        result = owner._accept_deployment_check(
                            body,
                            request_id=self.headers.get("X-Handoff-Request-ID", ""),
                            timestamp=self.headers.get("X-Handoff-Timestamp", ""),
                            signature=self.headers.get("X-Handoff-Signature", ""),
                            client_ip=self.client_address[0],
                        )
                        self._reply(200 if result.get("duplicate") else 202, result)
                        return
                    if self.path == SECRET_PREFLIGHT_PATH:
                        result = owner._accept_secret_preflight(
                            body,
                            request_id=self.headers.get("X-Handoff-Request-ID", ""),
                            timestamp=self.headers.get("X-Handoff-Timestamp", ""),
                            signature=self.headers.get("X-Handoff-Signature", ""),
                            client_ip=self.client_address[0],
                        )
                        self._reply(200, result, signed=True, request_id=result["request_id"])
                        return
                    if self.path == SECRET_PROVISION_PATH:
                        result = owner._accept_secret_provision(
                            body,
                            request_id=self.headers.get("X-Handoff-Request-ID", ""),
                            timestamp=self.headers.get("X-Handoff-Timestamp", ""),
                            signature=self.headers.get("X-Handoff-Signature", ""),
                            client_ip=self.client_address[0],
                        )
                        self._reply(200, result, signed=True, request_id=result["request_id"])
                        return
                    payload, fresh = owner._accept(
                        body,
                        path=self.path,
                        event_id=self.headers.get("X-Handoff-Event-ID", ""),
                        timestamp=self.headers.get("X-Handoff-Timestamp", ""),
                        signature=self.headers.get("X-Handoff-Signature", ""),
                        client_ip=self.client_address[0],
                    )
                    if payload["type"] == "task.created" and owner.wake_event is not None:
                        owner.wake_event.set()
                    if payload["type"] == FRONTEND_AGENT_QUESTION_EVENT:
                        try:
                            if owner.on_event is None:
                                self._reply(503, {"ok": False, "error": "frontend_queue_unavailable"})
                                return
                            # A prior inbox receipt does not prove the queue write succeeded.
                            owner.on_event(payload)
                        except (sqlite3.Error, OSError, ExecutionError):
                            self._reply(503, {"ok": False, "error": "frontend_queue_unavailable"})
                            return
                    elif owner.on_event is not None:
                        owner.on_event(payload)
                    self._reply(202 if fresh else 200, {"ok": True, "duplicate": not fresh, "task_id": payload["task_id"]})
                except _UnavailableError as exc:
                    self._reply(503, {"ok": False, "error": "deployment_check_unavailable", "reason": exc.message})
                except (SchemaError, ExecutionError) as exc:
                    self._reply(401 if isinstance(exc, ExecutionError) else 400, {"ok": False, "error": exc.message})
                except (ValueError, UnicodeError, json.JSONDecodeError):
                    self._reply(400, {"ok": False, "error": "通知正文不是合法 JSON"})

            def _reply(self, status: int, payload: dict, *, signed: bool = False, request_id: str = "") -> None:
                raw = _json_bytes(payload)
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                if signed:
                    response_timestamp = str(int(time.time()))
                    self.send_header("X-Handoff-Request-ID", request_id)
                    self.send_header("X-Handoff-Timestamp", response_timestamp)
                    self.send_header("X-Handoff-Signature", _signature(owner._secret, response_timestamp, raw))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, _format, *_args):
                return

        self._server = _WakeThreadingHTTPServer((host, port), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, name="handoff-wake-listener", daemon=True)
        self._thread.start()
        actual_host, actual_port = self._server.server_address[:2]
        return str(actual_host), int(actual_port)

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _prune_deployment_jobs(self, now: float) -> None:
        for key in [
            key for key, job in self._deployment_jobs.items()
            if job["state"] == "completed" and job["expires"] <= now
        ]:
            self._deployment_jobs.pop(key, None)

    def _accept_deployment_check(
        self,
        body: bytes,
        *,
        request_id: str,
        timestamp: str,
        signature: str,
        client_ip: str,
    ) -> dict:
        self._check_source(client_ip)
        try:
            sent_at = int(timestamp)
        except ValueError as exc:
            raise ExecutionError("部署检查请求时间戳非法") from exc
        if abs(int(time.time()) - sent_at) > self.config.max_skew_seconds:
            raise ExecutionError("部署检查请求已过期")
        if not hmac.compare_digest(signature, _signature(self._secret, timestamp, body)):
            raise ExecutionError("部署检查请求签名无效")
        payload = json.loads(body.decode("utf-8"))
        _validate_deployment_check(payload)
        if request_id != payload["request_id"]:
            raise ExecutionError("request_id 与正文不一致")
        if self.on_deployment_check is None:
            raise _UnavailableError("当前后端进程未启用部署提交图检查（需要 backend worker 或 backend panel）")
        digest = hashlib.sha256(body).hexdigest()
        now = time.monotonic()
        with self._deployment_lock:
            self._prune_deployment_jobs(now)
            existing = self._deployment_jobs.get(request_id)
            if existing is not None:
                if existing["digest"] != digest:
                    raise ExecutionError("相同 request_id 的部署检查正文不一致")
                return self._deployment_public(request_id, existing, duplicate=True)
            active = sum(job["state"] in ("queued", "running") for job in self._deployment_jobs.values())
            if active >= 4:
                raise _UnavailableError("后端部署提交图检查正忙，请稍后重试")
            if len(self._deployment_jobs) >= 4096:
                completed = [key for key, job in self._deployment_jobs.items() if job["state"] == "completed"]
                if completed:
                    oldest = min(completed, key=lambda key: self._deployment_jobs[key]["expires"])
                    self._deployment_jobs.pop(oldest, None)
                else:
                    raise _UnavailableError("后端部署提交图检查队列已满，请稍后重试")
            self._deployment_jobs[request_id] = {
                "task_id": payload["task_id"],
                "digest": digest,
                "state": "queued",
                "payload": dict(payload),
                "result": None,
                "expires": float("inf"),
            }
        try:
            threading.Thread(
                target=self._run_deployment_check,
                args=(request_id,),
                name="handoff-deployment-check",
                daemon=True,
            ).start()
        except RuntimeError as exc:
            with self._deployment_lock:
                job = self._deployment_jobs.get(request_id)
                if job is not None:
                    job["state"] = "completed"
                    job.pop("payload", None)
                    job["result"] = {
                        "schema_version": 1,
                        "request_id": request_id,
                        "task_id": payload["task_id"],
                        "status": "internal_error",
                        "reason": f"无法启动后端检查线程: {exc}",
                    }
                    job["expires"] = time.monotonic() + max(60, self.config.max_skew_seconds * 2)
        with self._deployment_lock:
            return self._deployment_public(request_id, self._deployment_jobs[request_id], duplicate=False)

    def _deployment_public(self, request_id: str, job: dict, *, duplicate: bool) -> dict:
        response = {
            "schema_version": 1,
            "request_id": request_id,
            "task_id": job["task_id"],
            "state": job["state"],
            "duplicate": duplicate,
        }
        if job["result"] is not None:
            response["result"] = dict(job["result"])
        return response

    def _run_deployment_check(self, request_id: str) -> None:
        with self._deployment_lock:
            job = self._deployment_jobs.get(request_id)
            if job is None:
                return
            job["state"] = "running"
            payload = dict(job.pop("payload"))
            callback = self.on_deployment_check
        try:
            if callback is None:
                raise _UnavailableError("当前后端进程未启用部署提交图检查")
            result = callback(payload)
            if not isinstance(result, dict) or not isinstance(result.get("status"), str) or not result["status"]:
                raise TypeError("部署检查回调未返回 status")
            normalized = dict(result)
            normalized.update(
                schema_version=1,
                request_id=request_id,
                task_id=payload["task_id"],
            )
        except Exception as exc:
            normalized = {
                "schema_version": 1,
                "request_id": request_id,
                "task_id": payload["task_id"],
                "target_sha": payload["target_sha"],
                "observed_sha": payload["observed_sha"],
                "status": "internal_error",
                "reason": f"后端部署检查异常 {type(exc).__name__}: {str(exc)[:500]}",
            }
        with self._deployment_lock:
            job = self._deployment_jobs.get(request_id)
            if job is not None:
                job["result"] = normalized
                job["state"] = "completed"
                job["expires"] = time.monotonic() + max(60, self.config.max_skew_seconds * 2)

    def _deployment_check_status(
        self,
        request_id: str,
        *,
        timestamp: str,
        signature: str,
        client_ip: str,
    ) -> dict:
        self._check_source(client_ip)
        try:
            sent_at = int(timestamp)
        except ValueError as exc:
            raise ExecutionError("部署检查结果查询时间戳非法") from exc
        if abs(int(time.time()) - sent_at) > self.config.max_skew_seconds:
            raise ExecutionError("部署检查结果查询已过期")
        if not ids.is_ulid(request_id):
            raise SchemaError("部署检查 request_id 不是合法 ULID")
        if not hmac.compare_digest(signature, _signature(self._secret, timestamp, request_id.encode("ascii"))):
            raise ExecutionError("部署检查结果查询签名无效")
        with self._deployment_lock:
            self._prune_deployment_jobs(time.monotonic())
            job = self._deployment_jobs.get(request_id)
            if job is None:
                return {"schema_version": 1, "request_id": request_id, "state": "unknown"}
            return self._deployment_public(request_id, job, duplicate=False)

    def _accept_secret_preflight(
        self,
        body: bytes,
        *,
        request_id: str,
        timestamp: str,
        signature: str,
        client_ip: str,
    ) -> dict:
        self._check_source(client_ip)
        try:
            sent_at = int(timestamp)
        except ValueError as exc:
            raise ExecutionError("通知时间戳非法") from exc
        if abs(int(time.time()) - sent_at) > self.config.max_skew_seconds:
            raise ExecutionError("通知已过期")
        if not hmac.compare_digest(signature, _signature(self._secret, timestamp, body)):
            raise ExecutionError("通知签名无效")
        payload = json.loads(body.decode("utf-8"))
        _validate_secret_preflight(payload)
        if request_id != payload["request_id"]:
            raise ExecutionError("request_id 与正文不一致")
        body_digest = hashlib.sha256(body).hexdigest()
        now = time.monotonic()
        with self._preflight_lock:
            self._preflight_receipts = {
                key: receipt
                for key, receipt in self._preflight_receipts.items()
                if receipt[0] > now
            }
            existing = self._preflight_receipts.get(request_id)
            if existing is not None:
                if existing[1] != body_digest:
                    raise ExecutionError("相同 request_id 的密钥预检正文不一致")
                return dict(existing[2])
            if len(self._preflight_receipts) >= 4096:
                oldest = min(self._preflight_receipts, key=lambda key: self._preflight_receipts[key][0])
                self._preflight_receipts.pop(oldest, None)

            app_config = getattr(self.config, "_app_config", None)
            if app_config is None:
                raise ExecutionError("后端密钥预检缺少应用配置")
            rows: list[dict] = []
            task_id = payload["task_id"]
            for index, raw_requirement in enumerate(payload["requirements"]):
                requirement = secret_files.normalize_requirement_for_config(
                    raw_requirement, app_config, where=f"requirements[{index}]"
                )
                ref, env = requirement["ref"], requirement["env"]
                if secret_files.preflight_allowed(app_config, ref, env):
                    # 只有本机配置授权的绑定可使用共享来源初始化任务快照。
                    value = secret_files.snapshot_task_secret(app_config, task_id, ref, env)
                elif secret_files.provisioned_binding_allowed(app_config, task_id, ref, env):
                    value = secret_files.task_secret(app_config, task_id, ref)
                else:
                    raise SchemaError(
                        f"requirements[{index}]: {env} → {ref} 未在后端本机授权"
                    )
                proof_value = None
                if value and requirement.get("same_value", True):
                    proof_value = secret_files.proof(
                        value,
                        control_secret=self._secret,
                        request_id=payload["request_id"],
                        challenge=payload["challenge"],
                        task_id=task_id,
                        ref=requirement["ref"],
                        env=requirement["env"],
                    )
                rows.append({
                    "ref": requirement["ref"],
                    "env": requirement["env"],
                    "present": bool(value),
                    "proof": proof_value,
                })
            response = {
                "schema_version": 2,
                "request_id": payload["request_id"],
                "task_id": task_id,
                "results": rows,
            }
            ttl = max(1, self.config.max_skew_seconds * 2)
            self._preflight_receipts[request_id] = (now + ttl, body_digest, response)
            return dict(response)

    def _accept_secret_provision(
        self,
        body: bytes,
        *,
        request_id: str,
        timestamp: str,
        signature: str,
        client_ip: str,
    ) -> dict:
        self._check_source(client_ip)
        try:
            sent_at = int(timestamp)
        except ValueError as exc:
            raise ExecutionError("通知时间戳非法") from exc
        if abs(int(time.time()) - sent_at) > self.config.max_skew_seconds:
            raise ExecutionError("通知已过期")
        if not hmac.compare_digest(signature, _signature(self._secret, timestamp, body)):
            raise ExecutionError("通知签名无效")
        payload = json.loads(body.decode("utf-8"))
        _validate_secret_provision(payload)
        if request_id != payload["request_id"]:
            raise ExecutionError("request_id 与正文不一致")

        app_config = getattr(self.config, "_app_config", None)
        if app_config is None:
            raise ExecutionError("后端密钥自动写入缺少应用配置")
        secrets_config = getattr(app_config, "secrets", None)
        if secrets_config is None or not getattr(secrets_config, "provision_enabled", False):
            raise ExecutionError("后端未开启密钥自动写入（secrets.provision_enabled）")

        allowed = tuple(getattr(secrets_config, "provision_refs", ()) or ())

        # 先把整批全部校验并解密，再落盘；避免某行非法时只写入前半批。
        decrypted: list[tuple[str, str, str]] = []  # (ref, env, value)
        for index, row in enumerate(payload["secrets"]):
            requirement = secret_files.normalize_requirement_for_config(
                {"ref": row["ref"], "env": row["env"]}, app_config, where=f"secrets[{index}]"
            )
            ref, env = requirement["ref"], requirement["env"]
            if allowed and ref not in allowed:
                raise ExecutionError(
                    f"密钥自动写入 secrets[{index}]: reference {ref!r} 不在后端 "
                    "secrets.provision_refs 允许列表"
                )
            value = secret_files.decrypt_provision_value(
                row["value"], control_secret=self._secret
            )
            decrypted.append((ref, env, value))

        task_id = payload["task_id"]
        written: list[str] = []
        for ref, env, value in decrypted:
            secret_files.write_task_secret(app_config, task_id, ref, value)
            secret_files.record_provisioned_binding(app_config, task_id, ref, env)
            written.append(ref)

        return {
            "schema_version": 2,
            "request_id": payload["request_id"],
            "task_id": task_id,
            "status": "written",
            "written": written,
        }

    def _accept(
        self,
        body: bytes,
        *,
        path: str,
        event_id: str,
        timestamp: str,
        signature: str,
        client_ip: str,
    ) -> tuple[dict, bool]:
        self._check_source(client_ip)
        try:
            sent_at = int(timestamp)
        except ValueError as exc:
            raise ExecutionError("通知时间戳非法") from exc
        if abs(int(time.time()) - sent_at) > self.config.max_skew_seconds:
            raise ExecutionError("通知时间戳已过期")
        expected = _signature(self._secret, timestamp, body)
        if not hmac.compare_digest(signature, expected):
            raise ExecutionError("通知签名无效")
        payload = json.loads(body.decode("utf-8"))
        _validate_payload(payload)
        expected_path = WAKE_PATH if payload["type"] == "task.created" else COMPLETE_PATH
        if path != expected_path:
            raise SchemaError(f"{payload['type']} 必须发送到 {expected_path}")
        if event_id != payload["event_id"]:
            raise SchemaError("通知头与正文的 event_id 不一致")
        fresh = self.inbox.record(payload, body=body, client_ip=client_ip)
        return payload, fresh

    def _check_source(self, client_ip: str) -> None:
        if not self._allowed:
            return
        ip = ipaddress.ip_address(client_ip)
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        if not any(ip.version == network.version and ip in network for network in self._allowed):
            raise ExecutionError(f"来源地址 {ip} 不在允许网段")


def _is_loopback_host(host: str) -> bool:
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def emit_task_completed(root: str | Path, config: NotificationConfig, task: dict, store_commit: str) -> dict:
    """Git push 成功后入队完成事件；由后台 notifier 签名和发送。"""
    if task.get("status") not in ("verified", "failed"):
        return {"status": "disabled", "reason": "not_terminal"}
    target = config.completion_url
    if not target:
        target = Inbox(config.inbox_path(Path(root))).completion_url(task["id"])
    if not target:
        return {"status": "disabled", "reason": "no_completion_url"}
    payload = task_completed_payload(task=task, store_commit=store_commit)
    notifier = None
    try:
        notifier = Notifier(root, config)
        event_id = notifier.enqueue(payload, url=target)
        return {
            "status": "pending",
            "delivery": "background_notifier",
            "event_id": event_id,
            "pending": notifier.outbox.pending_count(),
        }
    except (ConfigError, ExecutionError, SchemaError) as exc:
        status = notifier.outbox.status(payload["event_id"]) if notifier else None
        return {
            "status": "pending" if status else "error",
            "event_id": payload["event_id"],
            "error": exc.message,
        }


def emit_frontend_evidence_requested(
    root: str | Path,
    config: NotificationConfig,
    task: dict,
    store_commit: str,
    scenario_ids: list[str],
) -> dict:
    """Queue a signed, nonterminal hint on the existing completion callback URL.

    The key intentionally excludes revision/store_commit: multiple deliver runs for
    the same attempt, observed deployment and ready set are one request. A changed
    set, attempt or observed SHA gets a new key. Returning a result never accepts
    evidence or settles a task; retrying after a failed insert is safe.
    """
    candidate_id: str | None = None
    notifier: Notifier | None = None
    try:
        payload = frontend_evidence_requested_payload(
            task=task, store_commit=store_commit, scenario_ids=scenario_ids
        )
        _validate_payload(payload)
        candidate_id = payload["event_id"]
    except (SchemaError, KeyError, TypeError) as exc:
        return {
            "status": "error",
            "error": getattr(exc, "message", str(exc)),
        }
    target = config.completion_url
    try:
        if not target:
            target = Inbox(config.inbox_path(Path(root))).completion_url(task["id"])
        if not target:
            return {"status": "disabled", "reason": "no_completion_url"}
        _validate_event_url(target, COMPLETE_PATH, "通知目标 URL")
        notifier = Notifier(root, config)
        dedup_key = frontend_evidence_dedup_key(
            task_id=payload["task_id"],
            attempt=payload["attempt"],
            observed_sha=payload["observed_sha"],
            scenario_ids=payload["scenario_ids"],
        )
        event_id, inserted = notifier.enqueue_once(payload, url=target, dedup_key=dedup_key)
        row = notifier.outbox.status(event_id)
        return {
            "status": "pending" if row and row.get("delivered_at") is None else "sent",
            "delivery": "background_notifier",
            "event_id": event_id,
            "duplicate": not inserted,
            "pending": notifier.outbox.pending_count(),
        }
    except (ConfigError, ExecutionError, SchemaError, sqlite3.Error, OSError) as exc:
        persisted = None
        if notifier is not None and candidate_id:
            try:
                persisted = notifier.outbox.status(candidate_id)
            except sqlite3.Error:
                persisted = None
        result = {
            "status": "error",
            "event_id": candidate_id,
            "error": getattr(exc, "message", str(exc)),
        }
        if persisted is not None:
            result["status"] = "pending" if persisted.get("delivered_at") is None else "sent"
            result["delivery"] = "background_notifier"
            result["event_id"] = persisted["event_id"]
        return result


def emit_frontend_conversation_reply(
    root: str | Path,
    config: NotificationConfig,
    task: dict,
    store_commit: str,
    message_id: str,
) -> dict:
    """Queue a locator only after the reply is durable; safe to call on reconciliation."""
    event_id: str | None = None
    try:
        payload = frontend_conversation_reply_payload(
            task=task, store_commit=store_commit, message_id=message_id,
        )
        _validate_payload(payload)
        # Prefer the specific task owner's listener over a machine-wide fallback.
        task_url = Inbox(config.inbox_path(Path(root))).completion_url(payload["task_id"])
        target = task_url or config.completion_url
        if not target:
            return {"status": "disabled", "reason": "no_completion_url"}
        notifier = Notifier(root, config)
        dedup_key = f"{FRONTEND_CONVERSATION_REPLY_EVENT}:{payload['task_id']}:{message_id}"
        event_id, inserted = notifier.enqueue_once(payload, url=target, dedup_key=dedup_key)
        row = notifier.outbox.status(event_id)
        if row is None:
            raise ExecutionError("协作回复通知入队未持久化")
        return {
            "status": "sent" if row["delivered_at"] else "pending",
            "delivery": "background_notifier",
            "event_id": event_id,
            "duplicate": not inserted,
        }
    except (ConfigError, ExecutionError, SchemaError, sqlite3.Error, OSError, KeyError, TypeError) as exc:
        # Outbox failures cannot negate the already committed reply. No reply text
        # is supplied to this function; callers can retry with the same locator.
        return {"status": "error", "event_id": event_id, "error": getattr(exc, "message", str(exc))}


def emit_frontend_agent_question(
    root: str | Path,
    config: NotificationConfig,
    task: dict,
    store_commit: str,
    question_id: str,
    *,
    deadline_at: str | None = None,
) -> dict:
    """After Git publication, queue one locator to the task's original callback."""
    event_id: str | None = None
    try:
        payload = frontend_agent_question_payload(task=task, store_commit=store_commit, question_id=question_id)
        _validate_payload(payload)
        now = time.time()
        if _question_delivery_deadline(deadline_at, now) <= now:
            return {"status": "expired"}
        receipt = Inbox(config.inbox_path(Path(root))).original_creation_receipt(payload["task_id"])
        if receipt is None:
            return {"status": "awaiting_route", "reason": "missing_task_created_receipt"}
        target = receipt["reply_url"]
        if not target:
            return {"status": "disabled", "reason": "no_task_reply_url"}
        notifier = Notifier(root, config)
        dedup_key = frontend_agent_question_dedup_key(task_id=payload["task_id"], question_id=question_id)
        event_id, inserted = notifier.enqueue_once(
            payload, url=target, dedup_key=dedup_key, deadline_at=deadline_at,
        )
        row = notifier.outbox.status(event_id)
        if row is None:
            raise ExecutionError("原生提问通知入队未持久化")
        if not row["delivered_at"] and row["deadline_at"] <= time.time():
            return {"status": "expired", "event_id": event_id}
        return {
            "status": "sent" if row["delivered_at"] else "pending",
            "delivery": "background_notifier",
            "event_id": event_id,
            "duplicate": not inserted,
        }
    except (ConfigError, ExecutionError, SchemaError, sqlite3.Error, OSError, KeyError, TypeError, ValueError) as exc:
        return {"status": "error", "event_id": event_id, "error": getattr(exc, "message", str(exc))}


def replay_task_completed(
    root: str | Path,
    config: NotificationConfig,
    task: dict,
    *,
    dry_run: bool = False,
    store_commit: str | None = None,
) -> dict:
    """手动再发一次 task.completed 到创建任务的前端监听端口。

    目标地址按优先级反查，绝不硬编码 IP：
      1. 该任务原完成通知里记录的 URL（前端 task.created 的 reply_url）
      2. inbox 里登记的 reply_url
      3. 本机 notifications.completion_url

    正文优先复用原通知，只换 event_id / occurred_at。前端 inbox 按 event_id
    幂等，换 ID 才会把它当新事件重新排回原 Codex 会话；revision、store_commit、
    status 保持原值，避免前端核对时判成漂移。

    `store_commit` 用于没有历史通知可复用时现场重建正文。任务的 `_commit` 只是
    写入时的内存回传字段、不落任务单，所以调用方应传交接仓 git 历史里定位到的
    落盘 commit（见 TaskStore.task_commit）。
    """
    task_id = task["id"]
    if task.get("status") not in ("verified", "failed"):
        raise SchemaError("只有 verified / failed 任务才能重发完成通知")

    notifier = Notifier(root, config)
    history = notifier.outbox.last_payload(task_id, "task.completed")
    if history:
        payload = dict(history["payload"])
        source = "outbox"
        target = history["url"]
    else:
        commit = str(task.get("_commit") or "") or str(store_commit or "")
        if not _SHA_RE.fullmatch(commit):
            raise SchemaError(
                f"任务 {task_id} 没有可复用的完成通知，也定位不到它的落盘 commit"
                "（交接仓历史里查不到该任务单）；请确认任务单已提交并推送后再重发"
            )
        payload = task_completed_payload(task=task, store_commit=commit)
        source = "task"
        target = ""

    target = (
        target
        or Inbox(config.inbox_path(Path(root))).completion_url(task_id)
        or config.completion_url
        or ""
    )
    if not target:
        raise ConfigError(
            f"找不到任务 {task_id} 的前端回程地址：该任务不是从前端监听端口创建的"
            "（没有 task.created 记录），也没有配置 notifications.completion_url"
        )
    _validate_event_url(target, COMPLETE_PATH, "前端完成通知地址")

    payload["event_id"] = ids.ulid()
    payload["occurred_at"] = iso()
    common = {
        "task_id": task_id,
        "target": target,
        "event_id": payload["event_id"],
        "revision": payload["revision"],
        "store_commit": payload["store_commit"],
        "payload_source": source,
    }
    if dry_run:
        return {"status": "dry_run", "delivered": False, **common}

    event_id = notifier.enqueue(payload, url=target)
    delivery = notifier.send_due(event_id=event_id)
    delivered = delivery["sent"] == 1 and delivery["failed"] == 0
    return {
        "status": "sent" if delivered else "failed",
        "delivered": delivered,
        **common,
        "delivery": delivery,
    }


def reconcile_completed(
    root: str | Path,
    config: NotificationConfig,
    tasks: list[dict],
    commit_for: Callable[[str], str],
    *,
    dry_run: bool = False,
) -> dict:
    """对账并补发「从未入队过」的 task.completed（完成通知自愈）。

    正常路径由 store._write 在进入 verified/failed 时入队；进程被硬杀、旧版本
    bug 或配置缺失都可能让完成事件静默漏掉（历史上就发生过一次）。这里靠
    outbox 反查：终态任务只要还没有任何 task.completed 记录（含仍在退避重试
    的 pending），就用 replay_task_completed 补发一次。

    已经有通知历史的任务一律跳过——即使它还在 pending 也由后台 notifier 按
    退避重试，绝不在对账里再造一个事件，避免重复唤醒前端会话。
    """
    notifier = Notifier(root, config)
    scanned = 0
    missing: list[str] = []
    skipped_with_history = 0
    replayed: list[dict] = []
    failures: list[dict] = []

    for task in tasks:
        if task.get("status") not in ("verified", "failed"):
            continue
        scanned += 1
        task_id = task["id"]
        if notifier.outbox.last_payload(task_id, "task.completed"):
            skipped_with_history += 1
            continue
        missing.append(task_id)
        try:
            result = replay_task_completed(
                root,
                config,
                task,
                dry_run=dry_run,
                store_commit=commit_for(task_id),
            )
        except (ConfigError, ExecutionError, SchemaError) as exc:
            failures.append({"task_id": task_id, "error": exc.message})
            continue
        replayed.append({"task_id": task_id, **result})

    return {
        "scanned": scanned,
        "missing": missing,
        "skipped_with_history": skipped_with_history,
        "replayed": replayed,
        "failures": failures,
        "dry_run": dry_run,
    }
