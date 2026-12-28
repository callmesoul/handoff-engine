"""Drive persisted frontend questions through the original DSH backend session."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field

from handoff import notification
from handoff.agent_questions import AgentQuestionReceipts, AgentQuestionsStore
from handoff.conversation import MAX_REPLY_BYTES, ConversationStore, change_eligible, public_message
from handoff.errors import ConfigError, ConflictError, HandoffError, LeaseError, TaskNotFound
from handoff.http_client import HttpClient
from handoff.sanitize import redact
from handoff.store import TaskStore

from . import session_index

_LEASE_SECONDS = 120
_HEARTBEAT_SECONDS = 35
# The host has its own, shorter, execution limit and is responsible for safe cancellation.
_REPLY_WAIT_SECONDS = 330
_IDLE_SECONDS = 12
_POLL_SECONDS = 2
_IDLE_TASK_STATES = frozenset({
    "delivered", "awaiting_merge", "merged", "deployed", "verifying",
    "verified", "frontend_accepted", "failed",
})


def question_prompt(message: dict) -> str:
    # No mutable task snapshot in this prompt: after a lost acknowledgement or
    # an engine restart the same request id must carry exactly the same bytes.
    return (
        f"这是交接任务 {message['task_id']} 的一条前端只读追问。仅根据本会话已有上下文回答；"
        "不要调用工具、执行操作、改代码或数据，也不要披露密钥、私密日志、推理或真实业务记录。"
        "无法从已有信息确认时，明确说明缺什么，不要猜。下面是问题，请用简明中文直接答复。\n\n"
        f"{message['text']}"
    )


@dataclass
class _Pending:
    row: dict
    deadline: float
    renew_at: float
    admitted: bool = False
    result: tuple[str, str] | None = None
    execution: threading.Thread | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    delivery: dict | None = None
    lost: bool = False


class ConversationPump:
    """A single dispatcher per Studio; Git leases fence all processes.

    Starting/polling the host is intentionally separate from finishing the Git
    message. Losing either acknowledgement never changes the host request id.
    """

    def __init__(self, service, token, *, client=None, clock=time.monotonic):
        self.service = service
        self.store = service._store()
        self.conversations = ConversationStore(self.store)
        self.worker_id = service.config.panel.worker_id
        self.token = token
        self.client = client or HttpClient(timeout=8, allow_private=True, retries=0, use_proxy=False)
        self.clock = clock
        self.stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._pending: _Pending | None = None
        self._dispatch = threading.Lock()
        self._reconcile_at = 0.0
        self._notice_due: dict[str, float] = {}
        self._notice_cursor = 0
        self._question_receipts = AgentQuestionReceipts(self.store)
        self._question_receipt_due = 0.0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="studio-conversation", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        pending = self._pending
        if pending is not None:
            pending.cancel.set()
        # Do not release the Git lease early while the host may still be busy.
        # Another process will reclaim the same request when the lease expires.

    def _loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.step()
            except Exception as exc:  # noqa: BLE001 - one broken sweep must not stop the queue
                self.service._pump_log(f"协作队列本轮未推进（{type(exc).__name__}）")
            self.stop_event.wait(_POLL_SECONDS if self._pending else _IDLE_SECONDS)

    def _session(self, task: dict, row: dict) -> tuple[str | None, str | None]:
        local = session_index.task_sessions(session_index.index_path(self.service.root), task["id"])
        if row["status"] == "running":
            # Never let another Studio mistake a private session on this backend
            # for a missing session just because its lease expired.
            sid = row.get("session_id")
            if sid and any(item["session_id"] == sid and item["attempt"] == row["attempt"] for item in local):
                return sid, None
            return None, None
        asked_attempt = row["submitted_attempt"] or 1
        entry = next((item for item in local if item["attempt"] == asked_attempt), None)
        if entry is None:
            # No local evidence that this engine owns the requested session.
            # Leave the question queued for its original backend Studio.
            return None, None
        if asked_attempt != task["attempt"]:
            return None, "任务在排队期间已进入另一轮执行。为避免串到其他会话，请确认后重新提交。"
        return entry["session_id"], None

    def step(self) -> None:
        if not self._dispatch.acquire(blocking=False):
            return
        try:
            self._step()
        finally:
            self._dispatch.release()

    def _reconcile_question_receipts(self) -> None:
        tick = self.clock()
        if tick < self._question_receipt_due:
            return
        self._question_receipt_due = tick + _IDLE_SECONDS
        if not self._question_receipts.path.is_file():
            return
        # No long Git backoff on the background conversation loop. Leave a
        # failed receipt in the spool, even if the run or process has ended.
        store = TaskStore(self.store.root, self.store.config, push=self.store.push_enabled, sync_wait_seconds=0)
        try:
            self._question_receipts.reconcile(AgentQuestionsStore(store))
        except (HandoffError, OSError, sqlite3.Error):
            self.service._pump_log("后端提问答复回执待重新对账")

    def history(self, task_id: str) -> dict:
        task = self.conversations.task_snapshot(task_id)
        rows = self.conversations.list(task_id, sync=False)
        enabled = self.service.config.panel.conversation_changes is True
        head = next((row for row in rows if row["status"] in ("queued", "running")), None)
        output = []
        for row in rows:
            entry = public_message(row)
            if row["kind"] == "change" and row["status"] == "queued":
                session_id, problem = self._session(task, row)
                entry["reject_change"] = bool(session_id or problem)
                entry["approve_change"] = bool(
                    enabled and head is row and session_id and not problem and change_eligible(task, row)
                )
            output.append(entry)
        return {
            "messages": output,
            "agent_questions": AgentQuestionsStore(self.store).list(task_id),
            "capabilities": {"change": enabled, "approve_change": enabled},
        }

    def act(self, task_id: str, message_id: str, *, approve: bool) -> dict:
        if approve and self.service.config.panel.conversation_changes is not True:
            raise ConfigError("未启用追加改动审批")
        if not self._dispatch.acquire(blocking=False):
            raise ConflictError("协作队列正在同步，请刷新后重试")
        try:
            rows = self.conversations.list(task_id)
            row = next((item for item in rows if item["id"] == message_id and item["kind"] == "change"), None)
            if row is None:
                raise TaskNotFound("找不到追加请求")
            task = self.conversations.task_snapshot(task_id)
            sid, problem = self._session(task, row)
            if sid is None and problem is None:
                raise ConflictError("请在拥有原后端 DSH 会话的 Studio 操作")
            if not approve:
                return self.conversations.reject_change(task_id, message_id=message_id, worker_id=self.worker_id)
            if row["delivery"] is not None:
                return row  # Lost acknowledgement of an exact, already approved request.
            if not (sid and not problem and change_eligible(task, row)):
                raise ConflictError("原任务或会话不再满足追加条件")
            if self._pending is not None or not self.service._reserve_conversation(task_id):
                raise ConflictError("后端会话正在执行，请稍后重试")
            keep_slot = False
            try:
                runner = self.service._strict_conversation_runner(sid)
                if not runner.supports_strict_resume():
                    raise ConfigError("当前 DSH 宿主未确认支持隔离续聊，未审批或派发")
                claimed = self.conversations.approve_change(
                    task_id, message_id=message_id, worker_id=self.worker_id,
                    session_id=sid, parent_attempt=task["attempt"], lease_seconds=_LEASE_SECONDS,
                )
                if claimed is None:
                    raise ConflictError("请求不是等待审批的队首或任务已变化，请刷新")
                now = self.clock()
                pending = _Pending(claimed, float("inf"), now + _HEARTBEAT_SECONDS)
                self._pending = pending
                keep_slot = True
                if claimed.get("recovery_only"):
                    return claimed  # A concurrent original approval may have already started work.
                pending.execution = threading.Thread(
                    target=self._execute_change, args=(pending, runner), name="studio-conversation-change", daemon=True,
                )
                try:
                    pending.execution.start()
                except RuntimeError:
                    pending.execution = None  # Record a blocked receipt on the next dispatch tick.
                return claimed
            finally:
                if not keep_slot:
                    self.service._release_conversation(task_id)
        finally:
            self._dispatch.release()

    def _execute_change(self, pending: _Pending, runner) -> None:
        try:
            self.service._execute_conversation_change(pending.row, runner, pending.cancel)
        except Exception as exc:  # An uncertain execution is reconciled, never dispatched again.
            self.service._pump_log(f"追加改动未走完交付（{type(exc).__name__}）")

    def _step(self) -> None:
        if self.stop_event.is_set():
            return
        self._reconcile_question_receipts()
        if self._pending is not None:
            self._advance(self._pending)
            return
        rows = self.conversations.ready()
        if self.clock() >= self._reconcile_at:
            try:
                self._reconcile_notices()
            except (HandoffError, OSError):
                self.service._pump_log("协作回执待重新对账")
            self._reconcile_at = self.clock() + 60
        for row in rows:
            if self.stop_event.is_set():
                break
            if row["kind"] == "change":
                if row["status"] == "running" and self._recover_change(row):
                    return
                continue  # Manual approval is the only entry point for queued changes.
            task_id = row["task_id"]
            try:
                task = self.conversations.task_snapshot(task_id)
            except TaskNotFound:
                continue
            cancelled = task["status"] == "cancelled"
            if task["status"] not in _IDLE_TASK_STATES and not cancelled:
                continue
            sid, problem = self._session(task, row)
            if cancelled and (row["status"] != "running" or sid is not None):
                problem = "任务已取消，未继续处理这条追问。"
                if row["status"] != "running":
                    sid = None
            if sid is None and problem is None:
                continue
            if sid is not None and problem is None:
                # Avoid claiming a message while the bridge is known not to be installed.
                try:
                    self.service._require_route()
                    self.token()
                except ConfigError:
                    continue
            if not self.service._reserve_conversation(task_id):
                continue
            keep_slot = False
            try:
                claimed = self.conversations.claim(
                    task_id, message_id=row["id"], worker_id=self.worker_id,
                    session_id=sid, lease_seconds=_LEASE_SECONDS,
                    attempt=row["attempt"] if row["status"] == "running" else task["attempt"],
                    allowed_task_states={"cancelled"} if cancelled else _IDLE_TASK_STATES,
                )
                if claimed is None:
                    continue
                now = self.clock()
                self._pending = _Pending(claimed, now + _REPLY_WAIT_SECONDS, now + _HEARTBEAT_SECONDS)
                if problem:
                    self._pending.result = ("blocked", problem)
                keep_slot = True
            except ConflictError:
                continue
            finally:
                if not keep_slot:
                    self.service._release_conversation(task_id)
            self._advance(self._pending)
            return

    def _recover_change(self, row: dict) -> bool:
        task_id = row["task_id"]
        try:
            task = self.conversations.task_snapshot(task_id)
        except TaskNotFound:
            return False
        sid, _ = self._session(task, row)
        if not sid or not self.service._reserve_conversation(task_id):
            return False
        keep_slot = False
        try:
            claimed = self.conversations.approve_change(
                task_id, message_id=row["id"], worker_id=self.worker_id,
                session_id=sid, parent_attempt=row["attempt"], lease_seconds=_LEASE_SECONDS,
            )
            if claimed is None:
                return False
            self._pending = _Pending(claimed, float("inf"), self.clock() + _HEARTBEAT_SECONDS)
            keep_slot = True
            self._advance(self._pending)
            return True
        finally:
            if not keep_slot:
                self.service._release_conversation(task_id)

    def _change_receipt(self, pending: _Pending) -> tuple[str, str]:
        child_id = pending.row["delivery"]["task_id"]
        pending.delivery = {"task_id": child_id}
        try:
            task = self.conversations.task_snapshot(child_id)
        except TaskNotFound:
            return "blocked", "追加交付单不可用；为避免重复执行，系统不会自动重跑。"
        status, result = task["status"], task.get("result") or {}
        pending.delivery["status"] = status
        if status in ("delivered", "awaiting_merge", "merged", "deployed", "verifying", "verified", "frontend_accepted"):
            if result.get("pr_url") and result.get("head_sha"):
                pending.delivery.update(pr_url=result["pr_url"], head_sha=result["head_sha"])
                return "replied", "已在原后端会话完成追加改动并创建独立 PR，等待人工审核。原任务交付记录未改动。"
            if status == "delivered" and not result.get("changed_paths"):
                return "replied", "原后端会话已完成检查，本次没有代码改动，未创建 PR。"
        if status == "failed":
            return "failed", "追加交付未完成。请后端查看原会话及独立交付单；系统不会自动重跑。"
        return "blocked", "追加执行未确认完成。请后端核对原会话、交付单及远端分支；系统不会自动重跑。"

    def _advance(self, pending: _Pending) -> None:
        row = pending.row
        args = dict(message_id=row["id"], worker_id=self.worker_id, claim_id=row["claim_id"])
        try:
            if pending.lost:
                if pending.execution is not None and pending.execution.is_alive():
                    return
                raise LeaseError("续聊租约已失效")
            now = self.clock()
            if now >= pending.renew_at:
                self.conversations.heartbeat(row["task_id"], lease_seconds=_LEASE_SECONDS, **args)
                pending.renew_at = self.clock() + _HEARTBEAT_SECONDS
            if pending.result is None:
                if row["kind"] == "change":
                    if pending.execution is not None and pending.execution.is_alive():
                        return
                    pending.result = self._change_receipt(pending)
                elif now >= pending.deadline:
                    pending.result = ("blocked", "暂时无法确认原后端会话的回复。没有切换会话或修改交付状态；请后端检查原会话。")
                else:
                    pending.result = self._host_step(pending)
            if pending.result is None:
                return
            state, reply = pending.result
            if row["kind"] == "question" and state == "replied" and self.conversations.task_snapshot(row["task_id"])["status"] == "cancelled":
                state, reply = "blocked", "任务已取消，未记录这条回复。"
                pending.result = (state, reply)
            self.conversations.finish(row["task_id"], state=state, reply=reply, delivery=pending.delivery, **args)
        except (LeaseError, TaskNotFound):
            pending.cancel.set()
            pending.lost = True
            if pending.execution is not None and pending.execution.is_alive():
                return
            self._pending = None
            self.service._release_conversation(row["task_id"])
            return
        self._pending = None
        self.service._release_conversation(row["task_id"])
        self._reconcile_at = 0.0

    def _host_step(self, pending: _Pending) -> tuple[str, str] | None:
        row = pending.row
        try:
            route = self.service._require_route()
            headers = {"Authorization": f"Bearer {self.token()}", "Content-Type": "application/json"}
            if pending.admitted:
                response = self.client.request("GET", f"{route}/agent/question/{row['id']}", headers=headers, max_redirects=0)
                if response.status == 404:
                    pending.admitted = False
                    return None
            else:
                response = self.client.request(
                    "POST", f"{route}/agent/question", headers=headers, max_redirects=0,
                    body=json.dumps(dict(resumeSessionId=row["session_id"], requestId=row["id"],
                                         prompt=question_prompt(row)), ensure_ascii=False),
                )
        except (HandoffError, OSError):
            return None  # Delivery was possibly admitted; only retry with the same id.
        try:
            value = response.json()
        except ValueError:
            value = {}
        if not isinstance(value, dict):
            value = {}
        code = value.get("code")
        if response.status == 409 and code == "question/busy":
            return None
        if response.status == 409 and code == "question/unsafe-restore":
            return "blocked", "DSH 宿主的会话自动续跑策略不支持安全追问，请后端检查 Studio 配置。"
        if response.status >= 500 or response.status in (401, 403, 429):
            return None
        if response.status not in (200, 202):
            return "blocked", "原后端 DSH 会话不可用，或 Studio 宿主不支持只读追问。未新建会话。"
        if value.get("runId") != row["id"] or value.get("sessionId") != row["session_id"]:
            return "blocked", "无法核对回复属于这条消息和原后端会话，已停止。"
        pending.admitted = True
        state = value.get("state")
        if state in ("queued", "running"):
            return None
        answer = value.get("answer")
        if state == "completed" and isinstance(answer, str) and answer.strip():
            answer = redact(answer).encode("utf-8", errors="replace")
            if len(answer) > MAX_REPLY_BYTES:
                suffix = "\n[回复过长，已截断]"
                answer = answer[:MAX_REPLY_BYTES - len(suffix.encode("utf-8"))].decode("utf-8", errors="ignore") + suffix
                return "replied", answer
            return "replied", answer.decode("utf-8")
        if state == "blocked":
            return "blocked", "原后端 DSH 会话不能安全继续本轮，请后端检查会话状态。"
        return "failed", "原后端 DSH 会话没有产出可确认的回复，请查看后端会话后再试。"

    def _reconcile_notices(self) -> None:
        current = self.clock()
        rows = self.conversations.terminal(sync=False)
        if not rows:
            return
        count = 0
        start = self._notice_cursor % len(rows)
        for offset in range(len(rows)):
            index = (start + offset) % len(rows)
            self._notice_cursor = index
            row = rows[index]
            message_id = row["id"]
            if self._notice_due.get(message_id, 0.0) > current:
                continue
            if count >= 20:
                return  # Continue at this record so stale alerts cannot starve new ones.
            count += 1
            try:
                task = self.conversations.task_snapshot(row["task_id"])
                result = notification.emit_frontend_conversation_reply(
                    self.service.root, self.service.config.notifications, task,
                    self.conversations.commit_for(row["task_id"]), message_id,
                )
            except (HandoffError, OSError):
                self._notice_due[message_id] = current + 60
                continue
            self._notice_due[message_id] = float("inf") if result.get("status") in ("pending", "sent") else current + 300
