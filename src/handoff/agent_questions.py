"""Durable frontend answers for a running Agent's native question tool.

The native tool owns the suspended turn.  This module only carries its
structured question through the shared Git store to the task panel and carries
the validated answer back to the engine polling that same Agent run.
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Callable

from . import ids
from .errors import ConflictError, SchemaError, TaskNotFound
from .sanitize import clean
from .store import TaskStore
from .timeutil import iso, now

SCHEMA_VERSION = 1
_TASK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_STATUSES = frozenset({"waiting", "answered", "delivered", "expired"})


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
        if qid not in by_id or qid in seen:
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

    @staticmethod
    def _write(doc: dict) -> str:
        return json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    @staticmethod
    def public(call: dict) -> dict:
        result = {k: call.get(k) for k in ("id", "task_id", "run_id", "session_id", "attempt", "call_id", "questions", "status", "created_at", "answered_at", "delivered_at", "expired_at") if call.get(k) is not None}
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

    def _update(self, task_id: str, change: Callable[[dict], tuple[bool, Any]], message: str) -> Any:
        def prepare(base: str):
            doc = self._read(task_id, base)
            dirty, answer = change(doc)
            if not dirty:
                return {}, answer, message
            return {self._rel(task_id): self._write(doc)}, answer, message

        answer, _published = self.store._tree_transaction(prepare)
        return answer

    def answer(self, task_id: str, question_id: str, request_id: str, raw_answers: Any) -> dict:
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
            raise SchemaError("request_id 无效")
        if not isinstance(question_id, str) or not question_id:
            raise SchemaError("问题 id 无效")

        def change(doc: dict):
            row = next((r for r in doc["calls"] if r.get("id") == question_id), None)
            if row is None:
                raise TaskNotFound(f"任务 {task_id} 的这条问题不存在")
            if row.get("request_id") == request_id:
                return False, self.public(row)
            if row.get("status") != "waiting":
                raise ConflictError("问题已失效或已经回答，请刷新任务对话")
            answers = validate_answers(row["questions"], raw_answers)
            row.update(status="answered", answers=answers, request_id=request_id, answered_at=iso())
            return True, self.public(row)

        return self._update(task_id, change, f"frontend: answer agent question for {task_id}")

    def _discard_engine(self, task_id: str, question_id: str) -> None:
        def change(doc: dict):
            row = next((r for r in doc["calls"] if r.get("id") == question_id), None)
            if row is None or row.get("status") != "answered":
                return False, None
            row.update(status="expired", expired_at=iso())
            return True, None

        try:
            self._update(task_id, change, f"engine: reject undeliverable answer for {task_id}")
        except Exception:
            pass

    def _expire_engine(self, task_id: str, run_id: str) -> None:
        def change(doc: dict):
            changed = False
            for row in doc["calls"]:
                # "answered" is only a frontend receipt. If the run ends (or
                # delivery is definitively refused) before acknowledgement,
                # it must not remain displayed as awaiting the backend forever.
                if row.get("run_id") == run_id and row.get("status") in ("waiting", "answered"):
                    row.update(status="expired", expired_at=iso())
                    changed = True
            return changed, None

        try:
            self._update(task_id, change, f"engine: close pending agent questions for {task_id}")
        except Exception:
            # The original run outcome must not be replaced by a cleanup failure.
            pass

    def _ack_engine(self, task_id: str, question_id: str) -> None:
        def change(doc: dict):
            row = next((r for r in doc["calls"] if r.get("id") == question_id), None)
            if row is None or row.get("status") != "answered":
                return False, None
            row.update(status="delivered", delivered_at=iso())
            return True, None

        try:
            self._update(task_id, change, f"engine: deliver answer for agent question in {task_id}")
        except Exception:
            pass  # Host already accepted it; a later observation can reconcile status.


class AgentQuestionBridge:
    """Engine-side adapter between runner polling and the Git question store.

    Only this runner process publishes backend-originated records and leases.
    The panel process only appends a validated answer to an existing waiting row.
    """

    SYNC_INTERVAL = 1.0

    def __init__(self, store: TaskStore | None = None, *, emit: Callable[[str], None] | None = None):
        self.questions = AgentQuestionsStore(store) if store is not None else None
        self.emit = emit or (lambda _s: None)
        self.last_sync = 0.0
        self.last_message = ""
        self.announced: set[str] = set()
        self.acknowledged: set[str] = set()

    def _refresh(self) -> None:
        if self.questions is None or time.monotonic() - self.last_sync < self.SYNC_INTERVAL:
            return
        self.last_sync = time.monotonic()
        try:
            self.questions.store.sync()
        except Exception:
            pass  # Keep answers/status from the last available shared snapshot.

    def observe(self, *, task_id: str, run_id: str, session_id: str, attempt: Any, pending: Any) -> dict[str, dict]:
        """Publish new native questions and return answers awaiting host delivery."""
        if self.questions is None or not task_id or not run_id:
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
            def change(doc: dict):
                changed = False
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
                        })
                        changed = True
                return changed, None

            self.questions._update(task_id, change, f"engine: request frontend input for {task_id}")
            self.last_sync = time.monotonic()
            self._refresh()
            doc = self.questions._read(task_id)
        except Exception:
            return {}
        rows = {r.get("remote_id"): r for r in doc["calls"] if r.get("run_id") == run_id}
        for remote_id in safe:
            row = rows.get(remote_id["remote_id"])
            if row and row.get("id") not in self.announced:
                self.announced.add(row["id"])
                self.emit(f"后端正在等待前端回答：{row['questions'][0]['question'][:120]}")
        return {remote: dict(row) for remote, row in rows.items() if remote and row.get("status") == "answered" and isinstance(row.get("answers"), list) and row.get("id") not in self.acknowledged}

    def ack(self, task_id: str, row: dict) -> None:
        if self.questions is None:
            return
        self.acknowledged.add(row["id"])
        self.questions._ack_engine(task_id, row["id"])

    def discard(self, row: dict) -> None:
        """Stop retrying an answer the host definitively refused; retain its receipt."""
        self.acknowledged.add(row["id"])
        if self.questions is not None and row.get("task_id"):
            self.questions._discard_engine(row["task_id"], row["id"])

    def finish(self, task_id: str, run_id: str) -> None:
        if self.questions is not None and task_id and run_id:
            self.questions._expire_engine(task_id, run_id)
