"""Durable frontend answers for a running Agent's native question tool.

The native tool owns the suspended turn. This module publishes the question to
the shared Git store, optionally wakes the original frontend agent, and returns
the first valid answer to the engine polling that same run.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import closing
from typing import Any, Callable, ContextManager

from . import ids
from .errors import ConflictError, SchemaError, TaskNotFound
from .sanitize import clean
from .store import TaskStore
from .timeutil import is_expired, iso, plus

SCHEMA_VERSION = 1
_TASK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
AGENT_REPLY_SECONDS = 120


def _text(value: Any, limit: int, *, required: bool = False) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise SchemaError("问题的文本字段必须是字符串")
    value = clean(value, limit)
    if required and not value.strip():
        raise SchemaError("问题缺少必填文本")
    return value


def sanitize_questions(raw: Any) -> list[dict]:
    """Keep only the public, size-limited part of native question payloads."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= 24:
        raise SchemaError("问题列表必须包含 1–24 个问题")
    result: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise SchemaError("问题格式无效")
        qid = item.get("id")
        if not isinstance(qid, str) or not qid or len(qid) > 128 or qid in seen:
            raise SchemaError("问题 id 无效或重复")
        seen.add(qid)
        options = item.get("options") or []
        if not isinstance(options, list) or len(options) > 24:
            raise SchemaError("问题选项格式无效")
        public_options = []
        labels: set[str] = set()
        for option in options:
            if isinstance(option, str):
                label, description = _text(option, 300, required=True), ""
            elif isinstance(option, dict):
                label = _text(option.get("label"), 300, required=True)
                description = _text(option.get("description"), 800)
            else:
                raise SchemaError("问题选项格式无效")
            if label in labels:
                raise SchemaError("问题选项标签重复")
            labels.add(label)
            public_options.append({"label": label, "description": description})
        row = {
            "id": qid,
            "question": _text(item.get("question"), 4000, required=True),
            "header": _text(item.get("header"), 300),
            "detail": _text(item.get("detail") or item.get("description"), 8000),
            "multiSelect": bool(item.get("multiSelect")),
            "options": public_options,
        }
        result.append(row)
    return result


def validate_answers(questions: list[dict], raw: Any) -> list[dict]:
    """Return native-shaped answers, rejecting ids/labels the backend did not ask."""
    if not isinstance(raw, list) or len(raw) != len(questions):
        raise SchemaError("每个问题都必须恰好提交一条回答")
    by_id = {q["id"]: q for q in questions}
    answers: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise SchemaError("回答格式无效")
        qid = item.get("id")
        if not isinstance(qid, str) or qid not in by_id or qid in seen:
            raise SchemaError("回答的问题 id 无效或重复")
        seen.add(qid)
        question = by_id[qid]
        selected = item.get("selected") or []
        if not isinstance(selected, list) or any(not isinstance(v, str) for v in selected):
            raise SchemaError("选项回答必须是字符串列表")
        labels = {o["label"] for o in question["options"]}
        if len(set(selected)) != len(selected) or any(v not in labels for v in selected):
            raise SchemaError("回答包含后端未提供的选项")
        if not question["multiSelect"] and len(selected) > 1:
            raise SchemaError("单选题只能选择一个选项")
        if isinstance(item.get("custom"), str) and len(item["custom"]) > 8000:
            raise SchemaError("补充说明不能超过 8000 个字符")
        custom = _text(item.get("custom"), 8000)
        if not selected and not custom.strip():
            raise SchemaError("请选择选项或填写补充说明")
        # Native DSH semantics: free text replaces the choice on a single-select
        # question, and supplements selected labels only on a multi-select one.
        if not question["multiSelect"] and custom:
            selected = []
        answers.append({"id": qid, "selected": selected, "custom": custom})
    return answers


class AgentQuestionsStore:
    """One append-only-by-call snapshot per task, using TaskStore's fast-forward transactions."""

    def __init__(self, store: TaskStore):
        self.store = store

    @staticmethod
    def _rel(task_id: str) -> str:
        if not isinstance(task_id, str) or not _TASK.fullmatch(task_id):
            raise SchemaError("任务 id 无效")
        return f"agent-questions/{task_id}.json"

    @staticmethod
    def _empty(task_id: str) -> dict:
        return {"schema_version": SCHEMA_VERSION, "task_id": task_id, "calls": []}

    @classmethod
    def _parse(cls, task_id: str, text: str | None) -> dict:
        if text is None:
            return cls._empty(task_id)
        try:
            doc = json.loads(text)
        except (ValueError, TypeError) as exc:
            raise SchemaError("协作问题记录 JSON 损坏") from exc
        if not isinstance(doc, dict) or doc.get("schema_version") != SCHEMA_VERSION or doc.get("task_id") != task_id or not isinstance(doc.get("calls"), list):
            raise SchemaError("协作问题记录格式无效")
        return doc

    def _read(self, task_id: str, base: str | None = None) -> dict:
        rev = base or self.store._tree_head()
        return self._parse(task_id, self.store._blob_text(rev, self._rel(task_id)))

    def task_at(self, task_id: str, base: str) -> dict:
        """Read the task at the same Git base as the question transaction."""
        self._rel(task_id)
        path = self.store.task_path(task_id).relative_to(self.store.root).as_posix()
        text = self.store._blob_text(base, path)
        if text is None:
            raise TaskNotFound("交接任务不存在", task_id=task_id)
        try:
            task = json.loads(text)
        except ValueError as exc:
            raise SchemaError("交接任务 JSON 损坏") from exc
        if not isinstance(task, dict) or task.get("id") != task_id:
            raise SchemaError("交接任务格式无效")
        return task

    @staticmethod
    def _write(doc: dict) -> str:
        return json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    @staticmethod
    def response_mode(call: dict) -> str:
        deadline = call.get("agent_deadline_at")
        if call.get("human_reason") or not isinstance(deadline, str):
            return "human"
        try:
            return "human" if is_expired(deadline) else "agent"
        except ValueError:
            return "human"

    @staticmethod
    def public(call: dict) -> dict:
        result = {k: call[k] for k in (
            "id", "task_id", "run_id", "session_id", "attempt", "call_id", "questions", "status",
            "created_at", "answered_at", "delivered_at", "expired_at", "answered_by",
            "agent_deadline_at", "human_reason",
        ) if call.get(k) is not None}
        if call.get("status") == "waiting":
            result["response_mode"] = AgentQuestionsStore.response_mode(call)
        # A submitted answer remains visible even when the backend finished
        # before accepting it; the terminal status tells the reader delivery
        # was not confirmed.
        if isinstance(call.get("answers"), list):
            result["answers"] = call["answers"]
        return result

    def list(self, task_id: str, *, sync: bool = False) -> list[dict]:
        if sync:
            self.store.sync()
        return [self.public(row) for row in self._read(task_id)["calls"]]

    @staticmethod
    def _find(doc: dict, question_id: str) -> dict:
        row = next((r for r in doc["calls"] if r.get("id") == question_id), None)
        if row is None:
            raise TaskNotFound("该任务没有此后端问题", task_id=doc["task_id"], question_id=question_id)
        return row

    def get(self, task_id: str, question_id: str, *, sync: bool = False) -> dict:
        if sync:
            self.store.sync()
        base = self.store._tree_head()
        doc = self._read(task_id, base)
        row = self._find(doc, question_id)
        if row.get("status") == "waiting":
            try:
                self._require_live(row, self.task_at(task_id, base), doc)
            except (ConflictError, TaskNotFound):
                # A delayed session prompt must not invite an answer to an old
                # attempt even if its runner died before recording expiration.
                row = dict(row, status="expired")
        return self.public(row)

    @staticmethod
    def _current_run(doc: dict, attempt: int) -> str | None:
        active = doc.get("active_run")
        if isinstance(active, dict) and active.get("attempt") == attempt:
            return active.get("run_id")
        # Older producers did not publish a run fence. For an existing task
        # prefer the most recently observed run in that attempt.
        return next((r["run_id"] for r in reversed(doc["calls"])
                     if r.get("attempt") == attempt and r.get("run_id")), None)

    def pending_at(self, task_id: str, question_id: str, base: str, task: dict) -> dict:
        doc = self._read(task_id, base)
        row = self._find(doc, question_id)
        self._require_live(row, task, doc)
        return row

    @classmethod
    def _require_live(cls, row: dict, task: dict, doc: dict) -> None:
        if (
            row.get("status") != "waiting"
            or task.get("status") != "in_progress"
            or row.get("attempt") != task.get("attempt")
            or not row.get("run_id")
            or row.get("run_id") != cls._current_run(doc, task["attempt"])
        ):
            raise ConflictError("问题已失效或已经回答，请刷新任务对话")

    def _update(
        self, task_id: str, change: Callable[[dict, str], tuple[bool, Any]], message: str,
        *, commit_guard: Callable[[], ContextManager[None]] | None = None,
    ) -> Any:
        def prepare(base: str):
            doc = self._read(task_id, base)
            dirty, answer = change(doc, base)
            if not dirty:
                return {}, answer, message
            return {self._rel(task_id): self._write(doc)}, answer, message

        answer, _published = self.store._tree_transaction(prepare, commit_guard=commit_guard)
        return answer

    def answer(
        self, task_id: str, question_id: str, request_id: str, raw_answers: Any, *, source: str = "human",
        commit_guard: Callable[[], ContextManager[None]] | None = None,
    ) -> dict:
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
            raise SchemaError("request_id 无效")
        if not isinstance(question_id, str) or not question_id:
            raise SchemaError("问题 id 无效")
        if source not in ("human", "agent"):
            raise SchemaError("回答来源无效")

        def change(doc: dict, base: str):
            row = self._find(doc, question_id)
            if row.get("request_id") == request_id:
                if (row.get("answered_by", "human") == source
                        and row.get("answers") == validate_answers(row["questions"], raw_answers)):
                    return False, self.public(row)
                raise ConflictError("不能用同一 request_id 提交不同回答")
            self._require_live(row, self.task_at(task_id, base), doc)
            if source == "agent" and self.response_mode(row) != "agent":
                raise ConflictError("此问题已转人工，请勿再次自动回答")
            answers = validate_answers(row["questions"], raw_answers)
            row.update(status="answered", answers=answers, request_id=request_id, answered_at=iso(), answered_by=source)
            return True, self.public(row)

        return self._update(task_id, change, "frontend: answer backend question", commit_guard=commit_guard)

    def require_human(
        self, task_id: str, question_id: str, *, reason: str = "agent_deferred",
        commit_guard: Callable[[], ContextManager[None]] | None = None,
    ) -> dict:
        if reason not in ("agent_deferred", "no_route"):
            raise SchemaError("转人工原因无效")

        def change(doc: dict, base: str):
            row = self._find(doc, question_id)
            self._require_live(row, self.task_at(task_id, base), doc)
            if self.response_mode(row) == "human":
                return False, self.public(row)
            row["human_reason"] = reason
            return True, self.public(row)

        return self._update(task_id, change, "handoff: request human answer", commit_guard=commit_guard)

    def _discard_engine(self, task_id: str, question_id: str) -> None:
        def change(doc: dict, _base: str):
            row = next((r for r in doc["calls"] if r.get("id") == question_id), None)
            if row is None or row.get("status") != "answered":
                return False, None
            row.update(status="expired", expired_at=iso())
            return True, None

        try:
            self._update(task_id, change, f"engine: reject undeliverable answer for {task_id}")
        except Exception:
            pass

    def _expire_engine(self, task_id: str, run_id: str, *, preserve: set[str]) -> None:
        def change(doc: dict, _base: str):
            changed = False
            for row in doc["calls"]:
                # "answered" is only a frontend receipt. If the run ends (or
                # delivery is definitively refused) before acknowledgement,
                # it must not remain displayed as awaiting the backend forever.
                if (row.get("run_id") == run_id and row.get("status") in ("waiting", "answered")
                        and row.get("id") not in preserve):
                    row.update(status="expired", expired_at=iso())
                    changed = True
            return changed, None

        try:
            self._update(task_id, change, f"engine: close pending agent questions for {task_id}")
        except Exception:
            # The original run outcome must not be replaced by a cleanup failure.
            pass

    def confirm_receipts(self, task_id: str, receipts: list[dict]) -> None:
        by_id = {receipt["question_id"]: receipt for receipt in receipts}

        def change(doc: dict, _base: str):
            changed = False
            for row in doc["calls"]:
                receipt = by_id.get(row.get("id"))
                if (receipt is None or row.get("run_id") != receipt["run_id"] or not row.get("answers")
                        or row.get("status") not in ("answered", "expired")):
                    continue
                # A positively confirmed host receipt can correct expiration by
                # a concurrent run/cleanup on another engine instance.
                row.update(status="delivered", delivered_at=receipt["delivered_at"])
                row.pop("expired_at", None)
                changed = True
            return changed, None

        self._update(task_id, change, "engine: confirm delivery of backend question answer")


class AgentQuestionReceipts:
    """Local durable spool of positive host acknowledgements awaiting Git."""

    def __init__(self, store: TaskStore):
        self.path = store.runtime_dir / "agent-question-receipts.sqlite3"

    def add(self, receipt: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=2)) as conn, conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS receipts (
                question_id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
                run_id TEXT NOT NULL, delivered_at TEXT NOT NULL
            )""")
            conn.execute("""INSERT OR IGNORE INTO receipts(question_id, task_id, run_id, delivered_at)
                VALUES (:question_id, :task_id, :run_id, :delivered_at)""", receipt)

    def pending(self, *, limit: int = 50) -> list[dict]:
        if not self.path.is_file():
            return []
        with closing(sqlite3.connect(self.path, timeout=2)) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(
                "SELECT * FROM receipts ORDER BY delivered_at, question_id LIMIT ?", (limit,),
            )]

    def remove(self, receipts: list[dict]) -> None:
        if not receipts or not self.path.is_file():
            return
        with closing(sqlite3.connect(self.path, timeout=2)) as conn, conn:
            conn.executemany("DELETE FROM receipts WHERE question_id=:question_id", receipts)

    def reconcile(self, questions: AgentQuestionsStore) -> None:
        groups: dict[str, list[dict]] = {}
        for receipt in self.pending():
            groups.setdefault(receipt["task_id"], []).append(receipt)
        for task_id, receipts in groups.items():
            questions.confirm_receipts(task_id, receipts)
            self.remove(receipts)


class AgentQuestionBridge:
    """Engine-side adapter between runner polling and the Git question store.

    Only this runner process publishes backend-originated records and leases.
    The panel process only appends a validated answer to an existing waiting row.
    """

    def __init__(
        self, store: TaskStore | None = None, *, emit: Callable[[str], None] | None = None,
        notify: Callable[..., dict] | None = None,
    ):
        self.questions = AgentQuestionsStore(store) if store is not None else None
        self.receipts = AgentQuestionReceipts(store) if store is not None else None
        self.confirmed: dict[str, dict] = {}
        self._begun: set[tuple[str, str, int]] = set()
        self.emit = emit or (lambda _s: None)
        self.notify = notify
        self.notified: set[str] = set()
        self.notification_retries: dict[str, float] = {}
        self.announced: set[str] = set()
        self.acknowledged: set[str] = set()

    def begin(self, task_id: str, run_id: str, attempt: int) -> None:
        """Fence the previous run before this host starts polling for answers."""
        key = (task_id, run_id, attempt)
        if self.questions is None or not task_id or not run_id or key in self._begun:
            return

        def activate(doc: dict, base: str):
            # The first publication will set the fence; no commit is needed
            # for runs that have never had a question.
            if not doc["calls"]:
                return False, True
            task = self.questions.task_at(task_id, base)
            if task.get("status") != "in_progress" or task.get("attempt") != attempt:
                return False, False
            current = self.questions._current_run(doc, attempt)
            if current != run_id and any(r.get("run_id") == run_id for r in doc["calls"]):
                # A delayed poll from a superseded runner cannot reactivate it.
                return False, False
            active = {"attempt": attempt, "run_id": run_id}
            changed = doc.get("active_run") != active
            doc["active_run"] = active
            for row in doc["calls"]:
                if (row.get("run_id") != run_id and row.get("status") in ("waiting", "answered")
                        and row.get("id") not in self.confirmed):
                    row.update(status="expired", expired_at=iso())
                    changed = True
            return changed, True

        try:
            if self.questions._update(task_id, activate, "engine: fence backend question run"):
                self._begun.add(key)
        except Exception:
            pass  # Retry before the next observation. Never use an unconfirmed fence.

    def observe(self, *, task_id: str, run_id: str, session_id: str, attempt: Any, pending: Any) -> dict[str, dict]:
        """Publish new native questions and return answers awaiting host delivery."""
        if self.questions is None or not task_id or not run_id:
            return {}
        self._flush_receipts(task_id)
        key = (task_id, run_id, attempt)
        if key not in self._begun:
            self.begin(task_id, run_id, attempt)
        if key not in self._begun:
            return {}
        raw = pending if isinstance(pending, list) else []
        safe: list[dict] = []
        for item in raw:
            try:
                if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
                    continue
                safe.append({"remote_id": item["id"], "questions": sanitize_questions(item.get("questions"))})
            except SchemaError:
                continue
        try:
            def change(doc: dict, base: str):
                if not safe and not doc["calls"]:
                    return False, False
                task = self.questions.task_at(task_id, base)
                current = self.questions._current_run(doc, attempt)
                if task.get("status") != "in_progress" or task.get("attempt") != attempt or current not in (None, run_id):
                    return False, False
                changed = False
                if safe and doc.get("active_run") != {"attempt": attempt, "run_id": run_id}:
                    doc["active_run"] = {"attempt": attempt, "run_id": run_id}
                    changed = True
                active = {p["remote_id"] for p in safe}
                for row in doc["calls"]:
                    if row.get("run_id") == run_id and row.get("status") == "waiting" and row.get("remote_id") not in active:
                        row.update(status="expired", expired_at=iso())
                        changed = True
                for item in safe:
                    existing = next((r for r in doc["calls"] if r.get("remote_id") == item["remote_id"] and r.get("run_id") == run_id), None)
                    if existing is None:
                        doc["calls"].append({
                            "id": ids.ulid(), "task_id": task_id, "run_id": run_id, "session_id": session_id,
                            "attempt": attempt, "remote_id": item["remote_id"], "call_id": item["remote_id"],
                            "questions": item["questions"], "status": "waiting", "created_at": iso(),
                            **({"agent_deadline_at": plus(AGENT_REPLY_SECONDS)} if self.notify else {}),
                        })
                        changed = True
                return changed, True

            if not self.questions._update(task_id, change, "engine: publish backend question"):
                return {}
            base = self.questions.store._tree_head()
            doc = self.questions._read(task_id, base)
            task = self.questions.task_at(task_id, base)
            if (task.get("status") != "in_progress" or task.get("attempt") != attempt
                    or self.questions._current_run(doc, attempt) != run_id):
                return {}
        except Exception:
            return {}
        active = {item["remote_id"] for item in safe}
        rows = {r.get("remote_id"): r for r in doc["calls"] if r.get("run_id") == run_id}
        for remote_id in safe:
            row = rows.get(remote_id["remote_id"])
            if row and row.get("id") not in self.announced:
                self.announced.add(row["id"])
                self.emit(f"后端正在等待前端回答：{row['questions'][0]['question'][:120]}")
            if row and row.get("status") == "waiting":
                self._notify_question(task_id, base, row)
        return {
            remote: dict(row) for remote, row in rows.items()
            if remote in active and row.get("status") == "answered"
            and isinstance(row.get("answers"), list) and row.get("id") not in self.acknowledged
        }

    def _notify_question(self, task_id: str, base: str, row: dict) -> None:
        if self.notify is None or self.questions is None or self.questions.response_mode(row) != "agent":
            return
        question_id = row["id"]
        tick = time.monotonic()
        if question_id in self.notified or tick < self.notification_retries.get(question_id, 0):
            return
        self.notification_retries[question_id] = tick + 5
        try:
            task = self.questions.task_at(task_id, base)
            self.questions.pending_at(task_id, question_id, base, task)
            status = self.notify(task, base, question_id, deadline_at=row["agent_deadline_at"])["status"]
            if status == "disabled":
                self.questions.require_human(task_id, question_id, reason="no_route")
            if status in ("disabled", "expired", "pending", "sent"):
                self.notified.add(question_id)
                self.notification_retries.pop(question_id, None)
        except Exception:
            # The Git question remains answerable in the panel even if there is
            # no route or notification fails. Never abort the native turn here.
            pass

    def ack(self, task_id: str, row: dict) -> None:
        if self.questions is None:
            return
        receipt = self.confirmed.setdefault(row["id"], {
            "task_id": task_id, "question_id": row["id"], "run_id": row["run_id"], "delivered_at": iso(),
        })
        self.acknowledged.add(row["id"])
        if self.receipts is not None:
            try:
                self.receipts.add(receipt)
            except (OSError, sqlite3.Error):
                pass  # Keep the in-process acknowledgement for the next poll.
        self._flush_receipts(task_id)

    def _flush_receipts(self, task_id: str) -> None:
        if self.questions is None:
            return
        pending = [r for r in self.confirmed.values() if r["task_id"] == task_id]
        if not pending:
            return
        try:
            self.questions.confirm_receipts(task_id, pending)
        except Exception:
            return  # The local spool also allows a later process to reconcile.
        for receipt in pending:
            self.confirmed.pop(receipt["question_id"], None)
        if self.receipts is not None:
            try:
                self.receipts.remove(pending)
            except (OSError, sqlite3.Error):
                pass  # Processing the same positive receipt again is harmless.

    def discard(self, row: dict) -> None:
        """Stop retrying an answer the host definitively refused; retain its receipt."""
        self.acknowledged.add(row["id"])
        if self.questions is not None and row.get("task_id"):
            self.questions._discard_engine(row["task_id"], row["id"])

    def finish(self, task_id: str, run_id: str) -> None:
        if self.questions is not None and task_id and run_id:
            self._flush_receipts(task_id)
            self.questions._expire_engine(task_id, run_id, preserve=set(self.confirmed))
