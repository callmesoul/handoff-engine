"""Native backend questions retain structured history and return answers safely."""
import json
import threading

import pytest

from handoff import ids
from handoff.agent_questions import AgentQuestionBridge, AgentQuestionsStore, sanitize_questions, validate_answers
from handoff.config import Config
from handoff.errors import ConflictError, SchemaError, TaskNotFound
from handoff.store import TaskStore
from helpers import git, make_bare_remote, make_store_repo, make_task, repo_entry, write_config


@pytest.fixture
def setup(tmp_path):
    work, bare = make_store_repo(tmp_path)
    backend = make_bare_remote(tmp_path, "api", {"README.md": "test\n"})
    repos = [repo_entry("org/api", "backend", backend), repo_entry("org/web", "frontend", backend)]
    write_config(work, repos=repos)
    store = TaskStore(work, Config.load(work), sync_wait_seconds=0)
    task = store.create(make_task(ids.task_id(), base_sha=git(backend, "rev-parse", "dev")))

    peers = iter(range(1, 100))
    def clone(name=None):
        peer = tmp_path / (name or f"peer-{next(peers)}")
        git(tmp_path, "clone", str(bare), str(peer))
        git(peer, "config", "user.email", "peer@example.invalid")
        git(peer, "config", "user.name", "test peer")
        write_config(peer, repos=repos)
        return TaskStore(peer, Config.load(peer), sync_wait_seconds=0)

    return store, task, clone


QUESTION = {"id": "scope", "header": "范围", "question": "要处理哪些数据？", "detail": "只选择已确认的数据",
            "multiSelect": True, "options": [{"label": "订单", "description": "近期订单"}, {"label": "退款"}]}


def test_waiting_answer_delivery_and_persistent_history_across_clones(setup):
    store, task, clone = setup
    task_id = task["id"]
    bridge = AgentQuestionBridge(store)
    seed = {"id": "ask-1", "questions": [dict(QUESTION, detail="secret=top-secret-123") ]}
    assert bridge.observe(task_id=task_id, run_id="run-1", session_id="session-1", attempt=2, pending=[seed]) == {}
    # Polling the same waiting question does not rewrite Git history.
    head = git(store.root, "rev-parse", "HEAD")
    assert bridge.observe(task_id=task_id, run_id="run-1", session_id="session-1", attempt=2, pending=[seed]) == {}
    assert git(store.root, "rev-parse", "HEAD") == head

    panel_store = clone()
    panel = AgentQuestionsStore(panel_store)
    [waiting] = panel.list(task_id)
    assert waiting["status"] == "waiting" and waiting["run_id"] == "run-1"
    assert waiting["attempt"] == 2 and waiting["session_id"] == "session-1"
    assert waiting["questions"][0]["options"][0]["label"] == "订单"
    assert "top-secret-123" not in json.dumps(waiting, ensure_ascii=False)

    answers = [{"id": "scope", "selected": ["订单"], "custom": "密码 token=mySecret9876 只处理最近三天"}]
    saved = panel.answer(task_id, waiting["id"], "request-1", answers)
    assert saved["status"] == "answered" and saved["answers"][0]["selected"] == ["订单"]
    assert "mySecret9876" not in saved["answers"][0]["custom"]
    # Lost acknowledgement: same request id returns the same answer, different id conflicts.
    assert panel.answer(task_id, waiting["id"], "request-1", answers) == saved
    with pytest.raises(ConflictError):
        panel.answer(task_id, waiting["id"], "request-2", answers)

    ready = bridge.observe(task_id=task_id, run_id="run-1", session_id="session-1", attempt=2, pending=[seed])
    assert [row["id"] for row in ready.values()] == [waiting["id"]]
    row = ready["ask-1"]
    bridge.ack(task_id, row)
    assert bridge.observe(task_id=task_id, run_id="run-1", session_id="session-1", attempt=2, pending=[seed]) == {}
    bridge.finish(task_id, "run-1")
    # The completed task keeps the whole conversation record, after worker and DB are gone.
    history = AgentQuestionsStore(clone()).list(task_id)
    assert len(history) == 1 and history[0]["status"] == "delivered"
    assert history[0]["answers"][0]["custom"].endswith("只处理最近三天")
    assert history[0]["delivered_at"]


def test_pending_question_and_answer_recover_from_a_fresh_engine(setup):
    store, task, clone = setup
    task_id = task["id"]
    seed = {"id": "ask-recover", "questions": [QUESTION]}
    first = AgentQuestionBridge(TaskStore(store.root, Config.load(store.root), sync_wait_seconds=0))
    first.observe(task_id=task_id, run_id="run-recover", session_id="session-recover", attempt=1, pending=[seed])
    [waiting] = AgentQuestionsStore(clone()).list(task_id)
    # A new bridge attaches to the already persisted call instead of appending
    # another card. An answer submitted while the old engine was gone survives.
    second = AgentQuestionBridge(TaskStore(store.root, Config.load(store.root), sync_wait_seconds=0))
    assert second.observe(task_id=task_id, run_id="run-recover", session_id="session-recover", attempt=1, pending=[seed]) == {}
    assert len(AgentQuestionsStore(store).list(task_id)) == 1
    answer = [{"id": "scope", "selected": ["订单", "退款"]}]
    AgentQuestionsStore(clone()).answer(task_id, waiting["id"], "request-recovered", answer)

    # Recovery after an engine restart can deliver the durable answer once.
    third = AgentQuestionBridge(TaskStore(store.root, Config.load(store.root), sync_wait_seconds=0))
    ready = third.observe(task_id=task_id, run_id="run-recover", session_id="session-recover", attempt=1, pending=[seed])
    assert [row["id"] for row in ready.values()] == [waiting["id"]]
    third.ack(task_id, ready["ask-recover"])
    third.finish(task_id, "run-recover")
    [saved] = AgentQuestionsStore(clone()).list(task_id)
    assert saved["status"] == "delivered"
    assert saved["id"] == waiting["id"] and saved["answers"] == [dict(answer[0], custom="")]
    fourth = AgentQuestionBridge(TaskStore(store.root, Config.load(store.root), sync_wait_seconds=0))
    assert fourth.observe(task_id=task_id, run_id="run-recover", session_id="session-recover", attempt=1, pending=[seed]) == {}


def test_invalid_answers_do_not_mutate_and_expired_question_cannot_be_answered(setup):
    store, task, clone = setup
    task_id = task["id"]
    bridge = AgentQuestionBridge(store)
    seed = {"id": "ask-2", "questions": [QUESTION]}
    bridge.observe(task_id=task_id, run_id="run-2", session_id=None, attempt=1, pending=[seed])
    panel = AgentQuestionsStore(clone())
    [waiting] = panel.list(task_id)
    head = git(panel.store.root, "rev-parse", "HEAD")
    invalid = [
        [], [{"id": "other", "selected": ["订单"]}],
        [{"id": "scope", "selected": ["管理员"]}],
        [{"id": "scope", "selected": ["订单", "订单"]}],
        [{"id": "scope", "selected": [], "custom": "   "}],
        [{"id": "scope", "selected": ["订单"], "custom": "x" * 8001}],
    ]
    for value in invalid:
        with pytest.raises(SchemaError):
            panel.answer(task_id, waiting["id"], "bad", value)
    assert git(panel.store.root, "rev-parse", "HEAD") == head
    with pytest.raises(TaskNotFound):
        panel.answer(task_id, "missing", "bad", [{"id": "scope", "selected": ["订单"]}])
    # The host resolved/cancelled it without an answer.
    bridge.observe(task_id=task_id, run_id="run-2", session_id=None, attempt=1, pending=[])
    [expired] = AgentQuestionsStore(clone()).list(task_id)
    assert expired["status"] == "expired" and expired["expired_at"] and "answers" not in expired
    with pytest.raises(ConflictError):
        AgentQuestionsStore(clone()).answer(task_id, waiting["id"], "late", [{"id": "scope", "selected": ["订单"]}])


def test_single_select_and_redaction_limit_new_question_shapes():
    questions = sanitize_questions([
        {"id": "a", "question": "x" * 5000 + " Bearer abcdefghijklmnopqrstuvwxyz", "options": ["yes", "no"]},
        {"id": "b", "question": "补充", "multiSelect": True, "options": ["a", "b"]},
    ])
    assert len(questions[0]["question"]) <= 4000 and "abcdefghijklmnopqrstuvwxyz" not in questions[0]["question"]
    with pytest.raises(SchemaError):
        validate_answers(questions, [{"id": "a", "selected": ["yes", "no"]}, {"id": "b", "custom": "x"}])
    with pytest.raises(SchemaError):
        sanitize_questions([{"id": "a", "question": "q", "options": ["dup", "dup"]}])
    assert validate_answers(questions, [{"id": "a", "selected": ["yes"]}, {"id": "b", "selected": ["a", "b"]}])[1]["selected"] == ["a", "b"]
    # DSH single-select free text replaces the radio label; multi-select text
    # supplements its labels (see AskUserQuestionAnswerItem).
    assert validate_answers(questions, [{"id": "a", "selected": ["yes"], "custom": "只处理最近三天"}, {"id": "b", "selected": ["a"], "custom": "补充"}]) == [
        {"id": "a", "selected": [], "custom": "只处理最近三天"},
        {"id": "b", "selected": ["a"], "custom": "补充"},
    ]


def test_unconfirmed_answer_is_retained_but_not_shown_as_awaiting_backend(setup):
    store, task, clone = setup
    task_id = task["id"]
    bridge = AgentQuestionBridge(store)
    seed = {"id": "ask-lost", "questions": [QUESTION]}
    bridge.observe(task_id=task_id, run_id="run-lost", session_id="session-lost", attempt=1, pending=[seed])
    panel = AgentQuestionsStore(clone())
    [waiting] = panel.list(task_id)
    submitted = [{"id": "scope", "selected": ["订单"], "custom": "只处理最近三天"}]
    panel.answer(task_id, waiting["id"], "req-lost", submitted)
    ready = bridge.observe(task_id=task_id, run_id="run-lost", session_id="session-lost", attempt=1, pending=[])
    assert ready["ask-lost"]["id"] == waiting["id"]  # retained for delivery acknowledgement
    bridge.finish(task_id, "run-lost")  # backend exited before acknowledgement
    [ended] = AgentQuestionsStore(clone()).list(task_id)
    assert ended["status"] == "expired" and ended["expired_at"]
    assert ended["answers"] == submitted
    assert "delivered_at" not in ended


def test_host_rejection_marks_only_that_answer_undelivered(setup):
    store, task, clone = setup
    task_id = task["id"]
    bridge = AgentQuestionBridge(store)
    bridge.observe(task_id=task_id, run_id="run-refused", session_id="session-refused", attempt=1,
                   pending=[{"id": "call-a", "questions": [QUESTION]}, {"id": "call-b", "questions": [QUESTION]}])
    panel = AgentQuestionsStore(clone())
    first, second = panel.list(task_id)
    panel.answer(task_id, first["id"], "req-first", [{"id": "scope", "selected": ["订单"]}])
    ready = bridge.observe(task_id=task_id, run_id="run-refused", session_id="session-refused", attempt=1,
                          pending=[{"id": "call-a", "questions": [QUESTION]}, {"id": "call-b", "questions": [QUESTION]}])
    bridge.discard(ready["call-a"])
    statuses = {row["status"]: row for row in AgentQuestionsStore(clone()).list(task_id)}
    assert statuses["expired"]["id"] == first["id"] and statuses["expired"]["answers"][0]["selected"] == ["订单"]
    assert statuses["waiting"]["id"] == second["id"]


def test_runner_discards_definitive_rejection_but_retries_transient_delivery_error():
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dsh-handoff-studio" / "engine"))
    from handoff_studio.runner import DshAgentRunner
    runner = DshAgentRunner(bridge_url="http://127.0.0.1:1/handoff-studio", token="t", timeout_seconds=60, model="m", provider="p")
    emitted = []
    runner.on_event = emitted.append
    row = {"remote_id": "call-1", "answers": [{"id": "a", "selected": ["yes"], "custom": ""}]}
    for status, expected in [(400, "stale"), (409, "stale"), (429, "stale"), (503, "retry")]:
        class Reply:
            pass
        reply = Reply()
        reply.status = status
        reply.body = "{}"
        runner._client.request = lambda *a, _reply=reply, **kw: _reply
        assert runner._answer_question("run-1", row) == expected, status
    assert any("已停止重试" in line for line in emitted)


def test_runner_timer_pauses_and_posts_the_existing_native_answer(setup, monkeypatch):
    store, task, clone = setup
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dsh-handoff-studio" / "engine"))
    from handoff_studio import runner as runner_module
    from handoff_studio.runner import DshAgentRunner
    task_id = task["id"]
    bridge = AgentQuestionBridge(store)
    runner = DshAgentRunner(bridge_url="http://127.0.0.1:1/handoff-studio", token="t", timeout_seconds=60, model="m", provider="p")
    runner.question_bridge = bridge
    runner.version = lambda: "test"
    sent, polls = [], iter([1, 1])
    panel = AgentQuestionsStore(clone())
    def start(*a, **kw):
        return {"runId": "run-native", "sessionId": "session-native"}
    def poll(run, after):
        try:
            tick = next(polls)
        except StopIteration:
            payload = {"phase": "finished", "logs": [], "cursor": 1, "sessionId": "session-native", "text": json.dumps({"status": "completed", "summary": "ok", "changed_paths": [], "tests": [], "migration_required": False, "risks": [], "notes": "", "commit_message": "done", "report": None})}
            return payload
        waiting = panel.list(task_id)
        if not waiting:
            return {"phase": "running", "logs": [], "cursor": 1, "sessionId": "session-native", "questions": [{"id": "call-1", "questions": [QUESTION]}]}
        return {"phase": "running", "logs": [], "cursor": 1, "sessionId": "session-native", "questions": [{"id": "call-1", "questions": [QUESTION]}]}
    def request(method, url, **kw):
        if url.endswith("/answer"):
            sent.append(json.loads(kw["body"]))
            class Reply:
                status = 200
                body = '{"ok":true}'
            return Reply()
        raise AssertionError(url)
    runner._start = start
    runner._poll = poll
    runner._client.request = request
    monkeypatch.setattr(runner_module.time, "sleep", lambda _s: None)
    # First observation publishes the pending call. Answer it from the panel before third poll.
    class Clock:
        def __init__(self): self.value = 0.0
        def monotonic(self): return self.value
        def sleep(self, _s):
            self.value += 1.1
            waiting = AgentQuestionsStore(clone()).list(task_id)
            if waiting and waiting[0]["status"] == "waiting":
                panel.answer(task_id, waiting[0]["id"], "req-native", [{"id": "scope", "selected": ["订单", "退款"], "custom": ""}])
    clock = Clock()
    monkeypatch.setattr(runner_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(runner_module.time, "sleep", clock.sleep)
    ret = runner._poll
    runner._poll = lambda run, after: (setattr(clock, "value", clock.value + 0.02), ret(run, after))[1]
    emitted = []
    runner.on_event = emitted.append
    outcome, failure, logs = runner._run_once(Path(store.root), "perform task", task_id=task_id, attempt=1, cancel_event=threading.Event(), target={"model": "m", "provider": "p"}, deadline=0.01, allow_resume=False)
    assert outcome.status == "completed" and failure is None
    assert sent == [{"id": "call-1", "answers": [{"id": "scope", "selected": ["订单", "退款"], "custom": ""}]}]
    record = AgentQuestionsStore(clone()).list(task_id)[0]
    assert record["status"] == "delivered" and record["session_id"] == "session-native"
    assert any("已收到前端回答" in line for line in emitted)
