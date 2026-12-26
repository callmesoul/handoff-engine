"""Git-backed frontend/backend conversation queue, separate from task lifecycle.

An ordered snapshot per task gives every message one durable identity. The
shared task branch serializes submission, ownership and deletion even when
workers use different clones. No local database or task revision is involved.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections.abc import Collection
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import Callable
from urllib.parse import urlsplit

from . import ids, secrets
from .errors import ConflictError, LeaseError, SchemaError, TaskNotFound
from .gitcmd import git_out
from .sanitize import redact
from .store import Actor, TaskStore, _load_json_text
from .timeutil import iso, parse

logger = logging.getLogger(__name__)

MAX_TEXT_BYTES = 16_384
MAX_REPLY_BYTES = 32_768
MAX_DELIVERY_BYTES = 8_192
DEFAULT_LEASE_SECONDS = 600
_TERMINAL = frozenset({"replied", "failed", "blocked"})
_KINDS = frozenset({"question", "change"})
_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}")
_CHANGE_STATES = frozenset({"failed", "verified", "frontend_accepted", "delivered"})
_DELIVERED_STATES = frozenset({
    "delivered", "awaiting_merge", "merged", "deployed", "verifying", "verified", "frontend_accepted",
})
_DELIVERY_STATES = frozenset({
    "open", "claimed", "in_progress", "delivered", "awaiting_merge", "merged", "deployed",
    "verifying", "verified", "frontend_accepted", "failed", "cancelled",
})
_BACKEND_WORKER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_REJECTED_REPLY = "后端未批准本条变更请求。"
_REQUEST_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_PUBLIC_FIELDS = (
    "id", "task_id", "request_id", "kind", "role", "text", "status", "submitted_at",
    "submitted_attempt", "attempt", "finished_at", "reply",
)


def public_message(message: dict) -> dict:
    """Safe projection for callers that do not own the executor or its lease."""
    record = {field: message[field] for field in _PUBLIC_FIELDS}
    if message.get("kind") == "change" and message.get("delivery"):
        try:
            record["delivery"] = _change_delivery(message, message["delivery"])
        except SchemaError:
            pass  # Do not expose malformed or unrecognized Git data publicly.
    return record


def _child_id(task_id: str, message_id: str) -> str:
    return f"ho-{task_id[3:11]}-{message_id}"


def _change_delivery(message: dict, value: dict) -> dict:
    """Validate the only fields a linked delivery can expose to the frontend."""
    fields = ("task_id", "status", "pr_url", "head_sha")
    if (
        not isinstance(value, dict) or set(value) - set(fields)
        or value.get("task_id") != _child_id(message["task_id"], message["id"])
    ):
        raise SchemaError("变更交付回执与已批准的子任务不匹配")
    status = value.get("status")
    if "status" in value and (not isinstance(status, str) or status not in _DELIVERY_STATES):
        raise SchemaError("变更交付回执包含非法任务状态")
    sha = value.get("head_sha")
    if sha is not None and (not isinstance(sha, str) or not _SHA.fullmatch(sha)):
        raise SchemaError("变更交付回执包含非法提交 ID")
    url = value.get("pr_url")
    if url is not None:
        try:
            if not isinstance(url, str) or len(url) > 2048 or redact(url) != url or any(
                char.isspace() or ord(char) < 32 or char == "\\" for char in url
            ):
                raise ValueError
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https" or not parsed.hostname or "@" in parsed.netloc
                or not parsed.path.startswith("/") or parsed.query or parsed.fragment or "?" in url or "#" in url
            ):
                raise ValueError
        except (ValueError, UnicodeError) as exc:
            raise SchemaError("变更交付回执必须提供不带凭据的 HTTPS PR 链接") from exc
    return {key: value[key] for key in fields if key in value}


def _change_policy(task: dict) -> str | None:
    source, target = task.get("source") or {}, task.get("target") or {}
    scope = task.get("scope") or {}
    migration = task.get("migration") or {}
    acceptance = task.get("acceptance") or {}
    if source.get("role") != "frontend" or target.get("role") != "backend":
        return "仅前端到后端的任务支持会话变更"
    if task.get("conversation_origin"):
        return "会话变更的子任务不能作为新的变更来源"
    if not scope.get("allowed_paths"):
        return "原任务没有明确的代码修改范围"
    if migration.get("required") or migration.get("manual_approval_required") or not migration.get(
        "backward_compatible", True,
    ):
        return "原任务需要迁移或人工审批，请新建任务单独审核"
    if task.get("required_secrets") or task.get("require_business_evidence") or acceptance.get("evidence_scenarios"):
        return "原任务有密钥或业务取证要求，请新建任务单独审核"
    return None


def _quiescent(task: dict) -> bool:
    result = task.get("result") or {}
    return task.get("status") in _CHANGE_STATES and not (
        (result.get("pr_number") or result.get("pr_url")) and not result.get("merge_sha")
    )


def change_eligible(task: dict, message: dict) -> bool:
    """Local eligibility hint; approval repeats these checks on the shared branch."""
    return bool(
        message.get("task_id") == task.get("id") and message.get("kind") == "change"
        and message.get("status") == "queued" and message.get("submitted_attempt") == task.get("attempt")
        and _quiescent(task) and not _change_policy(task)
    )


def _record(message: dict) -> dict:
    return {key: value for key, value in message.items() if key != "request_digest"}


def _task_id(value: str) -> None:
    if not ids.is_task_id(value):
        raise SchemaError("任务 ID 格式非法")


def _message_id(value: str, field: str = "message_id") -> None:
    if not ids.is_ulid(value):
        raise SchemaError(f"{field} 格式非法")


def _tag(value: str, field: str, pattern: re.Pattern[str] = _TAG) -> None:
    # Identifiers are persisted verbatim for exact matching; do not accept a
    # value that would require redaction or contains control characters.
    if not isinstance(value, str) or not pattern.fullmatch(value) or redact(value) != value:
        raise SchemaError(f"{field} 格式非法")


def _body(value: str, field: str, limit: int) -> tuple[str, bytes]:
    if not isinstance(value, str):
        raise SchemaError(f"{field} 必须是文本")
    if len(value) > limit:
        raise SchemaError(f"{field} 超过 {limit} 字节")
    try:
        raw = value.encode("utf-8")
    except UnicodeEncodeError:
        raise SchemaError(f"{field} 不是合法 UTF-8 文本") from None
    if len(raw) > limit:
        raise SchemaError(f"{field} 超过 {limit} 字节")
    text = redact(value).strip()
    if not text:
        raise SchemaError(f"{field} 不能为空")
    if len(text.encode("utf-8")) > limit:
        raise SchemaError(f"{field} 脱敏后超过 {limit} 字节")
    return text, raw


def _delivery(value: dict | None) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise SchemaError("delivery 必须是对象")

    budget = MAX_DELIVERY_BYTES

    def visit(item, depth=0):
        nonlocal budget
        budget -= 1
        if budget < 0 or depth > 6:
            raise SchemaError("delivery 超出大小限制")
        if isinstance(item, dict):
            result = {}
            for key, entry in item.items():
                _tag(key, "delivery 字段名")
                probe = f"{key}=handoff-redaction-probe"
                if redact(probe) != probe:
                    result[key] = "[redacted]"
                else:
                    result[key] = visit(entry, depth + 1)
            return result
        if isinstance(item, list):
            return [visit(entry, depth + 1) for entry in item]
        if isinstance(item, str):
            if not item:
                return ""
            text, raw = _body(item, "delivery 文本", MAX_DELIVERY_BYTES)
            budget -= len(raw)
            if budget < 0:
                raise SchemaError("delivery 超出大小限制")
            return text
        if item is None or isinstance(item, bool):
            return item
        if type(item) is int and -(2**53) < item < 2**53:
            return item
        if type(item) is float and math.isfinite(item):
            return item
        raise SchemaError("delivery 包含非法值")

    result = visit(value)
    if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > MAX_DELIVERY_BYTES:
        raise SchemaError("delivery 超出大小限制")
    return result


def _lease_seconds(value: int | float) -> float:
    if type(value) not in (int, float) or not 0.001 <= value <= 86400:
        raise SchemaError("lease_seconds 必须介于 0.001 和 86400 之间")
    return float(value)


def _stamp(at: datetime) -> str:
    return at.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _expired(message: dict, at: datetime) -> bool:
    return parse(message["lease_expires_at"]) <= at


def _owns(message: dict | None, worker_id: str, claim_id: str, at: datetime) -> bool:
    return bool(
        message and message["status"] == "running"
        and (message["worker_id"], message["claim_id"]) == (worker_id, claim_id)
        and not _expired(message, at)
    )


def _json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def _set_claim(message: dict, worker_id: str, at: datetime, ttl: float) -> None:
    message.update(
        status="running", worker_id=worker_id, claim_id=ids.ulid(),
        claimed_at=_stamp(at), lease_expires_at=_stamp(at + timedelta(seconds=ttl)),
    )


def _head(messages: list[dict]) -> dict | None:
    return next((message for message in messages if message["status"] not in _TERMINAL), None)


class ConversationStore:
    def __init__(self, store: TaskStore, *, clock: Callable[[], datetime] | None = None):
        self.store = store
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _now(self) -> datetime:
        return self._clock().astimezone(timezone.utc)

    def _task_at(self, task_id: str, base: str) -> dict:
        path = self.store.task_path(task_id).relative_to(self.store.root).as_posix()
        raw = self.store._blob_text(base, path)
        if raw is None:
            raise TaskNotFound(f"任务单不存在: {task_id}", task_id=task_id)
        task = _load_json_text(raw)
        if task is None or task.get("id") != task_id or type(task.get("attempt")) is not int:
            raise SchemaError("无法读取任务会话的任务快照", task_id=task_id)
        return task

    def _check_route(self, task: dict) -> None:
        source, target = task.get("source"), task.get("target")
        if (
            not isinstance(source, dict) or source.get("role") != "frontend"
            or not isinstance(target, dict) or target.get("role") != "backend"
        ):
            raise SchemaError("仅前端到后端的任务支持会话")
        if task.get("status") == "cancelled":
            raise SchemaError("任务已取消，不能提交或执行会话")

    def _messages(self, task_id: str, base: str) -> list[dict]:
        path = self.store._conversation_path(task_id)
        raw = self.store._blob_text(base, path)
        if raw is None:
            # Do not overwrite an existing subtree or an unreadable snapshot.
            if self.store._tree_paths(base, path):
                raise SchemaError("无法读取任务会话快照", task_id=task_id)
            return []
        snapshot = _load_json_text(raw)
        if snapshot is None or snapshot.get("schema_version") != 1 or snapshot.get("task_id") != task_id:
            raise SchemaError("任务会话快照格式非法", task_id=task_id)
        messages = snapshot.get("messages")
        invalid = SchemaError("任务会话记录格式非法", task_id=task_id)
        if not isinstance(messages, list):
            raise invalid
        seen_ids: set[str] = set()
        seen_requests: set[str] = set()
        pending = False
        for message in messages:
            if (
                not isinstance(message, dict) or message.get("task_id") != task_id
                or not ids.is_ulid(message.get("id")) or message.get("role") != "frontend"
                or message.get("status") not in ("queued", "running", "replied", "failed", "blocked")
                or message.get("kind") not in ("question", "change")
                or not isinstance(message.get("request_id"), str)
                or not all(field in message for field in (
                    *_PUBLIC_FIELDS, "request_digest", "session_id", "worker_id", "claim_id", "claimed_at",
                    "lease_expires_at", "delivery",
                ))
                or message["id"] in seen_ids or message["request_id"] in seen_requests
            ):
                raise invalid
            if pending and message["status"] not in ("queued", "blocked"):
                raise invalid
            seen_ids.add(message["id"])
            seen_requests.add(message["request_id"])
            status = message["status"]
            pending = pending or status not in _TERMINAL
            if status == "running":
                try:
                    parse(message["lease_expires_at"])
                except (AttributeError, OverflowError, ValueError) as exc:
                    raise invalid from exc
                if not ids.is_ulid(message["claim_id"]):
                    raise invalid
        return messages

    def _read(self, operation, *, sync: bool):
        if sync:
            self.store.sync()
        # Readers that opt out of a refresh pin one Git object without waiting
        # on a writer's checkout/network lock. A ref update cannot change it.
        return operation(self.store._tree_head())

    def _require_publication(self) -> None:
        if self.store.has_remote() and not self.store.push_enabled:
            raise SchemaError("不能在禁用推送的模式下修改共享任务会话")

    def _snapshot_json(self, task_id: str, messages: list[dict]) -> str:
        return _json({"schema_version": 1, "task_id": task_id, "messages": messages})

    def _mutate(self, task_id: str, operation, action: str):
        _task_id(task_id)
        self._require_publication()

        def prepare(base: str) -> tuple[dict[str, str | None], dict | None, str]:
            task = self._task_at(task_id, base)
            messages = self._messages(task_id, base)
            changed, result = operation(task, messages, base)
            if not changed:
                return {}, result, ""
            return (
                {self.store._conversation_path(task_id): self._snapshot_json(task_id, messages)},
                result,
                f"handoff({task_id}): conversation {action}",
            )

        result, _ = self.store._tree_transaction(prepare)
        return result

    def task_snapshot(self, task_id: str, *, sync: bool = False) -> dict:
        """Committed task snapshot from the same Git source as conversations."""
        _task_id(task_id)
        return self._read(lambda base: self._task_at(task_id, base), sync=sync)

    def commit_for(self, task_id: str, *, sync: bool = False) -> str:
        """Last conversation commit on the selected task branch, or empty if none."""
        _task_id(task_id)
        return self._read(
            lambda base: git_out(
                self.store.root, "log", "-1", "--format=%H", base, "--",
                self.store._conversation_path(task_id),
            ),
            sync=sync,
        )

    def list(self, task_id: str, *, sync: bool = True) -> list[dict]:
        """FIFO submission order; ``sync=False`` reads the last known commit."""
        _task_id(task_id)

        def operation(base):
            self._task_at(task_id, base)
            return [_record(message) for message in self._messages(task_id, base)]

        return self._read(operation, sync=sync)

    def _all_messages(self, base: str):
        for path in self.store._tree_paths(base, "conversations"):
            rel = PurePosixPath(path)
            if rel.parent.as_posix() == "conversations" and rel.suffix == ".json" and ids.is_task_id(rel.stem):
                try:
                    self._task_at(rel.stem, base)
                    yield self._messages(rel.stem, base)
                except TaskNotFound:
                    continue
                except SchemaError as exc:
                    logger.warning("跳过有损坏会话记录的任务 %s: %s", rel.stem, exc.message)

    def ready(self, *, sync: bool = True) -> list[dict]:
        """At most one eligible FIFO head per task (queued or expired running)."""
        def operation(base):
            at = self._now()
            result = []
            for messages in self._all_messages(base):
                head = _head(messages)
                if head and (head["status"] == "queued" or _expired(head, at)):
                    result.append(_record(head))
            return result

        return self._read(operation, sync=sync)

    def terminal(self, *, sync: bool = True) -> list[dict]:
        """Durable result stream for notification replay; not an outbox itself."""
        return self._read(
            lambda base: [
                _record(message) for messages in self._all_messages(base)
                for message in messages if message["status"] in _TERMINAL
            ],
            sync=sync,
        )

    def submit(self, task_id: str, *, request_id: str, kind: str, text: str) -> dict:
        _tag(request_id, "request_id", _REQUEST_TAG)
        if not isinstance(kind, str) or kind not in _KINDS:
            raise SchemaError("kind 必须是 question 或 change")
        cleaned_text, raw = _body(text, "text", MAX_TEXT_BYTES)
        # Keep only a digest of the original body, not an unredacted copy. Two
        # different requests must conflict even if redaction masks the difference.
        digest = hashlib.sha256(raw).hexdigest()

        def operation(task, messages, base):
            for message in messages:
                if message["request_id"] == request_id:
                    if (message["kind"], message.get("request_digest")) != (kind, digest):
                        raise ConflictError("request_id 已用于不同内容的会话请求", task_id=task_id)
                    return False, _record(message)
            self._check_route(task)
            if kind == "change" and task.get("conversation_origin"):
                raise SchemaError("会话变更的子任务不能作为新的变更来源", task_id=task_id)
            message = {
                "id": ids.ulid(), "task_id": task_id, "request_id": request_id,
                "request_digest": digest, "kind": kind, "role": "frontend", "text": cleaned_text,
                "status": "queued", "submitted_at": _stamp(self._now()), "submitted_attempt": task["attempt"],
                "attempt": None, "session_id": None, "worker_id": None, "claim_id": None,
                "claimed_at": None, "lease_expires_at": None, "finished_at": None,
                "reply": None, "delivery": None,
            }
            messages.append(message)
            return True, _record(message)

        return self._mutate(task_id, operation, "submit")

    def claim(
        self, task_id: str, *, message_id: str, worker_id: str, session_id: str | None,
        lease_seconds: int | float = DEFAULT_LEASE_SECONDS, attempt: int | None = None,
        allowed_task_states: Collection[str] | None = None,
    ) -> dict | None:
        _message_id(message_id)
        _tag(worker_id, "worker_id")
        if session_id is not None:
            _tag(session_id, "session_id")
        if attempt is not None and (type(attempt) is not int or attempt < 0):
            raise SchemaError("attempt 必须是非负整数")
        if allowed_task_states is not None and (
            not isinstance(allowed_task_states, (list, tuple, set, frozenset))
            or any(not isinstance(status, str) for status in allowed_task_states)
        ):
            raise SchemaError("allowed_task_states 必须是状态集合")
        allowed = frozenset(allowed_task_states) if allowed_task_states is not None else None
        ttl = _lease_seconds(lease_seconds)

        def operation(task, messages, base):
            head = _head(messages)
            if not head or head["id"] != message_id:
                return False, None
            at = self._now()
            if head["kind"] == "change" and (session_id is not None or head["delivery"] is not None):
                return False, None  # Changes require a linked delivery reservation.
            if head["status"] == "running":
                if not _expired(head, at) or session_id != head["session_id"] or (
                    attempt is not None and attempt != head["attempt"]
                ):
                    return False, None
            else:
                if (attempt is not None and attempt != task["attempt"]) or (
                    allowed is not None and task.get("status") not in allowed
                ):
                    return False, None
                if session_id is not None:
                    self._check_route(task)
                head["attempt"] = task["attempt"]
                head["session_id"] = session_id
            _set_claim(head, worker_id, at, ttl)
            return True, _record(head)

        return self._mutate(task_id, operation, "claim")

    def approve_change(
        self, task_id: str, *, message_id: str, worker_id: str, session_id: str,
        parent_attempt: int, lease_seconds: int | float = DEFAULT_LEASE_SECONDS,
    ) -> dict | None:
        """Approve the FIFO head and create one deterministic, unclaimed delivery task.

        An expired reservation only renews ownership for reconciliation. It never
        creates/reopens a child. Its previous child/session binding is immutable.
        """
        _task_id(task_id)
        _message_id(message_id)
        _tag(worker_id, "worker_id", _BACKEND_WORKER)
        _tag(session_id, "session_id")
        if type(parent_attempt) is not int or parent_attempt < 0:
            raise SchemaError("parent_attempt 必须是非负整数")
        ttl = _lease_seconds(lease_seconds)
        child_id = _child_id(task_id, message_id)
        child_path = self.store.task_path(child_id).relative_to(self.store.root).as_posix()
        self._require_publication()

        def prepare(base: str):
            parent = self._task_at(task_id, base)
            if parent.get("conversation_origin"):
                raise SchemaError("会话变更的子任务不能作为新的变更来源", task_id=task_id)
            messages = self._messages(task_id, base)
            head = _head(messages)
            if not head or head["id"] != message_id or head["kind"] != "change":
                return {}, None, ""
            at = self._now()
            changes = {}
            if head["status"] == "running":
                if (
                    not _expired(head, at) or head["session_id"] != session_id
                    or head["attempt"] != parent_attempt or head["delivery"] != {"task_id": child_id}
                ):
                    return {}, None, ""
            else:
                if parent["attempt"] != parent_attempt or head["submitted_attempt"] != parent_attempt or not _quiescent(parent):
                    return {}, None, ""
                if reason := _change_policy(parent):
                    raise SchemaError(reason, task_id=task_id, message_id=message_id)
                if secrets.collect_requirements(parent, self.store.config):
                    raise SchemaError("原任务有密钥要求，请新建任务单独审核", task_id=task_id)
                if self.store._tree_paths(base, child_path):
                    raise ConflictError("会话派生的交付任务 ID 已存在", task_id=child_id)
                child = self._make_delivery_task(parent, head, child_id, at)
                self.store._validate(child)
                event = self.store._build_event(
                    child, event_type="task.created", actor=Actor("worker", worker_id),
                    summary="后端批准前端会话变更并创建关联交付任务", from_status=None, to_status="open",
                    metadata={"parent_task_id": task_id, "message_id": message_id, "parent_attempt": parent_attempt},
                )
                event_path = self.store.event_dir(child_id) / f"{event['event_id']}.json"
                changes.update({
                    child_path: _json(child), event_path.relative_to(self.store.root).as_posix(): _json(event),
                })
                head.update(attempt=parent_attempt, session_id=session_id, delivery={"task_id": child_id})
            recovered = head["status"] == "running"
            _set_claim(head, worker_id, at, ttl)
            head["recovery_only"] = recovered
            changes[self.store._conversation_path(task_id)] = self._snapshot_json(task_id, messages)
            return changes, _record(head), f"handoff({task_id}): conversation approve change"

        result, _ = self.store._tree_transaction(prepare)
        return result

    def _make_delivery_task(self, parent: dict, message: dict, child_id: str, at: datetime) -> dict:
        target = {field: parent["target"][field] for field in ("role", "repo", "base_ref")}
        environment = parent["acceptance"]["environment"]
        return {
            "schema_version": 1, "id": child_id, "revision": 1, "attempt": 0,
            "title": f"会话变更：{redact(parent['title'])}"[:120],
            "source": dict(parent["source"]), "target": target, "requirement": message["text"],
            "conversation_origin": {"task_id": parent["id"], "message_id": message["id"]},
            "scope": {field: list(parent["scope"][field]) for field in (
                "out_of_scope", "allowed_paths", "forbidden_paths",
            )},
            "acceptance": {"environment": environment, "checks": []},
            "contract": None, "repro": None, "status": "open", "claim": None,
            "migration": {
                "required": False, "backward_compatible": True, "plan": "", "rollback": "",
                "manual_approval_required": False,
            },
            "result": {
                **dict.fromkeys((
                    "branch", "head_sha", "pr_url", "pr_number", "merge_sha", "codex_run_id", "worktree",
                    "codex_thread_id", "notes",
                )),
                "changed_paths": [], "checks": [],
            },
            "deployment": {
                "status": "pending", "environment": environment,
                **dict.fromkeys(("target_sha", "observed_sha", "url", "updated_at", "error")),
            },
            "failure": None, "created_at": iso(at), "updated_at": iso(at),
        }

    def _guard_task_restart(self, task: dict, base: str) -> None:
        head = _head(self._messages(task["id"], base))
        if head and head["status"] == "running" and head["kind"] == "change" and head["delivery"]:
            raise LeaseError("该任务有已批准但未结束的会话变更，不能重新运行", task_id=task["id"])

    def claim_delivery_task(
        self, child_id: str, *, worker_id: str, claim_id: str, base_sha: str | None,
        lease_seconds: int | float, actor: Actor | None = None,
    ) -> dict:
        """The only valid entry into an approved child delivery's first attempt."""
        _task_id(child_id)
        _tag(worker_id, "worker_id", _BACKEND_WORKER)
        _message_id(claim_id, "claim_id")
        if not isinstance(base_sha, str) or not _SHA.fullmatch(base_sha):
            raise SchemaError("认领变更交付前必须固定 target.base_sha")
        ttl = _lease_seconds(lease_seconds)
        self._require_publication()

        def prepare(base: str):
            child = self._task_at(child_id, base)
            origin = child.get("conversation_origin") or {}
            parent_id, message_id = origin.get("task_id"), origin.get("message_id")
            if not ids.is_task_id(parent_id) or not ids.is_ulid(message_id) or child_id != _child_id(parent_id, message_id):
                raise LeaseError("变更交付任务没有有效的会话授权", task_id=child_id)
            parent = self._task_at(parent_id, base)
            head = _head(self._messages(parent_id, base))
            at = self._now()
            if (
                not _owns(head, worker_id, claim_id, at) or head["id"] != message_id or head["kind"] != "change"
                or head["delivery"] != {"task_id": child_id} or not head["session_id"]
                or head.get("recovery_only") is not False
                or head["attempt"] != parent["attempt"] or not _quiescent(parent) or _change_policy(parent)
            ):
                raise LeaseError("原会话的批准、上下文或租约已失效", task_id=child_id)
            if child["status"] != "open" or child["attempt"] != 0 or child["revision"] != 1:
                raise LeaseError("变更交付任务已启动或已改变，禁止重新执行", task_id=child_id)
            child.update(
                status="claimed", attempt=1, revision=2, updated_at=iso(at),
                claim={
                    "worker_id": worker_id, "claimed_at": iso(at), "heartbeat_at": iso(at),
                    "lease_expires_at": _stamp(at + timedelta(seconds=ttl)),
                },
            )
            child["target"]["base_sha"] = base_sha
            self.store._validate(child)
            event = self.store._build_event(
                child, event_type="claim.acquired", actor=actor or Actor("worker", worker_id),
                summary="通过原会话授权认领变更交付任务", from_status="open", to_status="claimed",
                metadata={"parent_task_id": parent_id, "message_id": message_id, "base_sha": base_sha},
            )
            event_path = self.store.event_dir(child_id) / f"{event['event_id']}.json"
            changes = {
                self.store.task_path(child_id).relative_to(self.store.root).as_posix(): _json(child),
                event_path.relative_to(self.store.root).as_posix(): _json(event),
            }
            return changes, child, f"handoff({child_id}): claim conversation delivery"

        result, sha = self.store._tree_transaction(prepare)
        return {**result, "_commit": sha}

    def reject_change(self, task_id: str, *, message_id: str, worker_id: str) -> dict:
        """Record a human decline without starting a session or creating a child."""
        _message_id(message_id)
        _tag(worker_id, "worker_id")

        def operation(task, messages, _base):
            if task.get("conversation_origin"):
                raise SchemaError("会话变更的子任务不能作为新的变更来源", task_id=task_id)
            message = next((entry for entry in messages if entry["id"] == message_id), None)
            if not message or message["kind"] != "change":
                raise ConflictError("找不到可拒绝的变更请求", task_id=task_id, message_id=message_id)
            if message["status"] == "blocked" and message["reply"] == _REJECTED_REPLY and message["claim_id"] is None:
                return False, _record(message)
            if message["status"] != "queued":
                raise ConflictError("只能拒绝尚未批准的变更请求", task_id=task_id, message_id=message_id)
            message.update(status="blocked", worker_id=worker_id, finished_at=_stamp(self._now()), reply=_REJECTED_REPLY)
            return True, _record(message)

        return self._mutate(task_id, operation, "reject change")

    def still_owner(
        self, task_id: str, *, message_id: str, worker_id: str, claim_id: str, sync: bool = True,
    ) -> bool:
        _message_id(message_id)
        _tag(worker_id, "worker_id")
        _message_id(claim_id, "claim_id")
        try:
            return any(
                message["id"] == message_id and _owns(message, worker_id, claim_id, self._now())
                for message in self.list(task_id, sync=sync)
            )
        except TaskNotFound:
            return False

    def heartbeat(
        self, task_id: str, *, message_id: str, worker_id: str, claim_id: str,
        lease_seconds: int | float = DEFAULT_LEASE_SECONDS,
    ) -> dict:
        _message_id(message_id)
        _tag(worker_id, "worker_id")
        _message_id(claim_id, "claim_id")
        ttl = _lease_seconds(lease_seconds)

        def operation(_task, messages, _base):
            message = _head(messages)
            at = self._now()
            if not message or message["id"] != message_id or not _owns(message, worker_id, claim_id, at):
                raise LeaseError("会话租约已失效", task_id=task_id, message_id=message_id)
            expiry = _stamp(at + timedelta(seconds=ttl))
            if parse(expiry) <= parse(message["lease_expires_at"]):
                return False, _record(message)
            message["lease_expires_at"] = expiry
            return True, _record(message)

        return self._mutate(task_id, operation, "heartbeat")

    def finish(
        self, task_id: str, *, message_id: str, worker_id: str, claim_id: str,
        state: str, reply: str, delivery: dict | None = None,
    ) -> dict:
        _message_id(message_id)
        _tag(worker_id, "worker_id")
        _message_id(claim_id, "claim_id")
        if not isinstance(state, str) or state not in _TERMINAL:
            raise SchemaError("state 必须是 replied、failed 或 blocked")
        cleaned_reply, _ = _body(reply, "reply", MAX_REPLY_BYTES)
        safe_delivery = _delivery(delivery)

        def operation(task, messages, base):
            message = next((entry for entry in messages if entry["id"] == message_id), None)
            receipt = safe_delivery
            if message and message["kind"] == "change":
                if message["delivery"] is None:
                    if receipt is not None or state == "replied":
                        raise SchemaError("未批准的变更请求不能包含交付回执")
                elif receipt is None:
                    receipt = message["delivery"]
                else:
                    receipt = _change_delivery(message, receipt)
            if message and message["status"] in _TERMINAL:
                if (message["worker_id"], message["claim_id"]) == (worker_id, claim_id):
                    if (message["status"], message["reply"], message["delivery"]) == (
                        state, cleaned_reply, receipt,
                    ):
                        return False, _record(message)
                    raise ConflictError("会话已结束，不能更改其回复", task_id=task_id, message_id=message_id)
            at = self._now()
            if not message or message is not _head(messages) or not _owns(message, worker_id, claim_id, at):
                raise LeaseError("会话租约已失效", task_id=task_id, message_id=message_id)
            if state == "replied":
                if message["session_id"] is None:
                    raise SchemaError("缺少固定的执行器会话，不能写入回复")
                self._check_route(task)
                if message["kind"] == "change" and (
                    safe_delivery is None or not receipt or receipt.get("status") not in _DELIVERED_STATES
                ):
                    raise SchemaError("变更回复需要已交付子任务的回执", task_id=task_id)
            if message["kind"] == "change" and receipt and set(receipt) != {"task_id"}:
                child = self._task_at(receipt["task_id"], base)
                child_result = child.get("result") or {}
                observed = {"status": child["status"], "pr_url": child_result.get("pr_url"), "head_sha": child_result.get("head_sha")}
                if (
                    child.get("conversation_origin") != {"task_id": task_id, "message_id": message_id}
                    or any(field in receipt and receipt[field] != observed[field] for field in observed)
                ):
                    raise SchemaError("变更回执与已提交的子任务状态或产物不符", task_id=task_id)
            message.update(
                status=state, reply=cleaned_reply, delivery=receipt,
                finished_at=_stamp(at), lease_expires_at=None,
            )
            return True, _record(message)

        return self._mutate(task_id, operation, "finish")
