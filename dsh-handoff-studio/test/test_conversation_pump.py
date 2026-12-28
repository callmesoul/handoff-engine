"""Delivery history and Studio dispatch exercised against a real Git remote."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "dsh-handoff-studio" / "engine"))

from helpers import git, make_store_repo, make_task, repo_entry, write_config
from handoff import ids
from handoff.agent_questions import AgentQuestionBridge, AgentQuestionReceipts, AgentQuestionsStore
from handoff.config import Config
from handoff.conversation import ConversationStore
from handoff.errors import ConfigError, TransportError
from handoff.http_client import Response
from handoff.store import TaskStore
from handoff.timeutil import iso
from handoff_studio import conversation, session_index


class Service:
    def __init__(self, root, store):
        self.root = root
        self.config = store.config
        self.store = store
        self.reserved = set()

    def _store(self):
        return self.store

    def _require_route(self):
        return "http://127.0.0.1:1234/handoff-studio"

    def _reserve_conversation(self, task_id):
        assert task_id not in self.reserved
        self.reserved.add(task_id)
        return True

    def _release_conversation(self, task_id):
        self.reserved.remove(task_id)

    def _pump_log(self, text):
        raise AssertionError(text)


class Bridge:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        assert kwargs["max_redirects"] == 0
        assert kwargs["headers"]["Authorization"] == "Bearer test"
        body = json.loads(kwargs["body"]) if method == "POST" else None
        self.calls.append((method, url, body))
        result = next(self.responses)
        if isinstance(result, Exception):
            raise result
        status, value = result
        return Response(status, url, {}, json.dumps(value))


@pytest.fixture()
def setup(tmp_path, monkeypatch):
    root, remote = make_store_repo(tmp_path)
    write_config(root, repos=[repo_entry("org/api", "backend", remote), repo_entry("org/web", "frontend", remote)])
    store = TaskStore(root, Config.load(root), sync_wait_seconds=0)
    task = make_task(ids.task_id(), base_sha=None)
    task["status"] = "failed"
    task["attempt"] = 1
    task["failure"] = {"stage": "codex", "code": "execution_error", "message": "old failure"}
    # This is a persisted past delivery/failure, not a transition under test.
    path = store.task_path(task["id"])
    path.write_text(json.dumps(task), encoding="utf-8")
    git(root, "add", str(path))
    git(root, "commit", "-m", "past delivery")
    git(root, "push", "origin", "main")
    notices = []

    def emit(_root, _config, task, commit, msg_id):
        notices.append((task["id"], commit, msg_id))
        return {"status": "pending"}

    monkeypatch.setattr(conversation.notification, "emit_frontend_conversation_reply", emit)
    return SimpleNamespace(root=root, store=store, task=task, notices=notices)


def submit(setup, request_id="once", text="What happened?"):
    return ConversationStore(setup.store).submit(setup.task["id"], request_id=request_id, kind="question", text=text)


def index(setup):
    session_index.record(session_index.index_path(setup.root), task_id=setup.task["id"], attempt=1,
                         session_id="session-original", status="failed")


def test_failed_task_keeps_history_and_uses_exact_original_session(setup):
    index(setup)
    task_id = setup.task["id"]
    first = submit(setup)
    second = submit(setup, "two", "And then?")

    def host(message, state, **extra):
        return dict(runId=message["id"], sessionId="session-original", state=state, **extra)

    bridge = Bridge([
        (409, {"code": "question/busy"}),
        TransportError("lost acknowledgement"),
        (202, host(first, "running")),
        (200, host(first, "completed", answer="The original session replied.")),
        (200, host(second, "completed", answer="Follow-up reply.")),
    ])
    service = Service(setup.root, setup.store)
    pump = conversation.ConversationPump(service, lambda: "test", client=bridge)
    for _ in range(6):
        pump.step()
    rows = ConversationStore(setup.store).list(task_id)
    assert [r["reply"] for r in rows] == ["The original session replied.", "Follow-up reply."]
    assert [call[0] for call in bridge.calls] == ["POST", "POST", "POST", "GET", "POST"]
    assert bridge.calls[0][2] == bridge.calls[1][2] == bridge.calls[2][2]
    assert bridge.calls[0][2]["requestId"] == first["id"]
    assert bridge.calls[0][2]["resumeSessionId"] == "session-original"
    assert "What happened?" in bridge.calls[0][2]["prompt"]
    assert ConversationStore(setup.store).task_snapshot(task_id) == setup.task
    assert {event[2] for event in setup.notices} == {first["id"], second["id"]}
    assert not service.reserved


def test_restarted_engine_reclaims_same_request_and_refuses_foreign_reply(setup):
    index(setup)
    row = submit(setup)
    task_id = setup.task["id"]
    age = datetime.now(timezone.utc) - timedelta(minutes=3)
    ConversationStore(setup.store, clock=lambda: age).claim(
        task_id, message_id=row["id"], worker_id="previous-engine", session_id="session-original",
        attempt=1, lease_seconds=5,
    )
    bridge = Bridge([(200, dict(runId=row["id"], sessionId="session-other", state="completed", answer="Do not expose"))])
    pump = conversation.ConversationPump(Service(setup.root, setup.store), lambda: "test", client=bridge)
    pump.step()
    saved = ConversationStore(setup.store).list(task_id)[0]
    assert saved["status"] == "blocked"
    assert "Do not expose" not in saved["reply"]
    assert bridge.calls[0][2]["resumeSessionId"] == "session-original"
    assert bridge.calls[0][2]["requestId"] == row["id"]


def test_offline_backend_without_local_session_does_not_steal_question(setup):
    submit(setup)
    bridge = Bridge([])
    pump = conversation.ConversationPump(Service(setup.root, setup.store), lambda: "test", client=bridge)
    pump.step()
    assert ConversationStore(setup.store).list(setup.task["id"])[0]["status"] == "queued"
    assert not bridge.calls


def test_uncertain_restore_is_blocked_without_another_host_attempt(setup):
    index(setup)
    row = submit(setup)
    bridge = Bridge([(409, {"code": "question/unsafe-restore"})])
    pump = conversation.ConversationPump(Service(setup.root, setup.store), lambda: "test", client=bridge)
    pump.step()
    pump.step()
    saved = ConversationStore(setup.store).list(setup.task["id"])[0]
    assert saved["id"] == row["id"] and saved["status"] == "blocked"
    assert "自动续跑" in saved["reply"]
    assert len(bridge.calls) == 1


def test_change_needs_explicit_safe_admission_and_no_retry_after_ambiguity(setup):
    index(setup)
    task_id = setup.task["id"]
    records = ConversationStore(setup.store)
    row = records.submit(task_id, request_id="change", kind="change", text="Adjust the handler")
    service = Service(setup.root, setup.store)
    service.config.panel = replace(service.config.panel, conversation_changes=True)
    bridge = Bridge([])
    pump = conversation.ConversationPump(service, lambda: "test", client=bridge)
    pump.step()
    assert pump.history(task_id)["messages"][0]["approve_change"] is True
    assert records.list(task_id)[0]["status"] == "queued"
    service._strict_conversation_runner = lambda _sid: SimpleNamespace(supports_strict_resume=lambda: False)
    with pytest.raises(ConfigError, match="未审批"):
        pump.act(task_id, row["id"], approve=True)
    assert records.list(task_id)[0]["delivery"] is None
    assert not service.reserved

    runner = SimpleNamespace(supports_strict_resume=lambda: True)
    calls = []

    def strict_runner(sid):
        assert sid == "session-original"
        return runner

    def execute(approval, actual_runner, cancel):
        assert actual_runner is runner
        assert not cancel.is_set()
        calls.append(approval["claim_id"])
        # A lost execution acknowledgement leaves only the reserved child;
        # reconciliation must never run the change a second time.

    service._strict_conversation_runner = strict_runner
    service._execute_conversation_change = execute
    approval = pump.act(task_id, row["id"], approve=True)
    assert approval["status"] == "running"
    assert pump.act(task_id, row["id"], approve=True)["delivery"] == approval["delivery"]
    pump._pending.execution.join(timeout=5)
    pump.step()
    saved = records.list(task_id)[0]
    assert saved["status"] == "blocked"
    assert saved["delivery"]["task_id"] == approval["delivery"]["task_id"]
    assert not service.reserved and not bridge.calls and len(calls) == 1
    assert records.task_snapshot(task_id) == setup.task


def test_notice_sweep_rotates_when_old_notifications_keep_failing(setup, monkeypatch):
    pump = conversation.ConversationPump(Service(setup.root, setup.store), lambda: "test", client=Bridge([]), clock=lambda: 100.0)
    task_id = setup.task["id"]
    rows = [{"id": f"message-{i}", "task_id": task_id} for i in range(22)]
    monkeypatch.setattr(pump.conversations, "terminal", lambda *, sync: rows)
    monkeypatch.setattr(pump.conversations, "commit_for", lambda _task_id: "a" * 40)
    seen = []
    monkeypatch.setattr(conversation.notification, "emit_frontend_conversation_reply",
                        lambda *_args: seen.append(_args[-1]) or {"status": "error"})
    pump._reconcile_notices()
    assert len(seen) == 20
    # Even if earlier entries could immediately retry, the later entries go first.
    pump._notice_due.clear()
    pump._reconcile_notices()
    assert seen[20:22] == ["message-20", "message-21"]



def test_pump_recovers_native_answer_receipt_left_by_an_ended_run(setup):
    task_id = setup.task["id"]
    path = setup.store.task_path(task_id)
    path.write_text(json.dumps(dict(setup.task, status="in_progress", failure=None)), encoding="utf-8")
    git(setup.root, "add", str(path))
    git(setup.root, "commit", "-m", "active test run")
    git(setup.root, "push", "origin", "main")

    questions = AgentQuestionsStore(setup.store)
    observer = AgentQuestionBridge(setup.store)
    observer.observe(task_id=task_id, attempt=1, run_id="run-before-stop", session_id="session-original",
                     pending=[{"id": "ask-one", "questions": [{"id": "scope", "question": "继续？", "options": ["是", "否"]}]}])
    [row] = questions.list(task_id)
    questions.answer(task_id, row["id"], "req-one", [{"id": "scope", "selected": ["是"]}])
    observer.finish(task_id, "run-before-stop")
    assert questions.get(task_id, row["id"])["status"] == "expired"

    spool = AgentQuestionReceipts(setup.store)
    timestamp = iso()
    spool.add({"task_id": task_id, "question_id": row["id"], "run_id": "run-before-stop", "delivered_at": timestamp})
    pump = conversation.ConversationPump(Service(setup.root, setup.store), lambda: "test", client=Bridge([]))
    pump.step()
    delivered = questions.get(task_id, row["id"], sync=True)
    assert delivered["status"] == "delivered" and "expired_at" not in delivered
    assert delivered["delivered_at"] == timestamp and not spool.pending()
