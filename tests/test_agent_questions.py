"""Native backend questions retain structured history and return answers safely."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
from types import SimpleNamespace
import threading

import pytest

from handoff import cli, ids
from handoff.agent_questions import AgentQuestionBridge, AgentQuestionReceipts, AgentQuestionsStore, sanitize_questions, validate_answers
from handoff.config import Config
from handoff.errors import ConflictError, SchemaError, StoreSyncError, TaskNotFound
from handoff.frontend_session import FrontendSessions
from handoff.store import Actor, TaskStore
from handoff.timeutil import plus
from helpers import git, make_bare_remote, make_store_repo, make_task, repo_entry, write_config


@pytest.fixture
def setup(tmp_path):
    work, bare = make_store_repo(tmp_path)
    backend = make_bare_remote(tmp_path, "api", {"README.md": "test\n"})
    repos = [repo_entry("org/api", "backend", backend), repo_entry("org/web", "frontend", backend)]
    write_config(work, repos=repos)
    store = TaskStore(work, Config.load(work), sync_wait_seconds=0)
    task = store.create(make_task(ids.task_id(), base_sha=git(backend, "rev-parse", "dev")))

    task = start_attempt(store, task["id"])

    peers = iter(range(1, 100))
    def clone(name=None):
        peer = tmp_path / (name or f"peer-{next(peers)}")
        git(tmp_path, "clone", str(bare), str(peer))
        git(peer, "config", "user.email", "peer@example.invalid")
        git(peer, "config", "user.name", "test peer")
        write_config(peer, repos=repos)
        return TaskStore(peer, Config.load(peer), sync_wait_seconds=0)

    return store, task, clone


def start_attempt(store, task_id):
    claimed = store.claim(task_id, worker_id="test-worker")
    return store.transition(task_id, "in_progress", expected_revision=claimed["revision"], summary="start")


QUESTION = {"id": "scope", "header": "范围", "question": "要处理哪些数据？", "detail": "只选择已确认的数据",
            "multiSelect": True, "options": [{"label": "订单", "description": "近期订单"}, {"label": "退款"}]}


def test_waiting_answer_delivery_and_persistent_history_across_clones(setup):
    store, task, clone = setup
    task_id = task["id"]
    bridge = AgentQuestionBridge(store)
    seed = {"id": "ask-1", "questions": [dict(QUESTION, detail="secret=top-secret-123") ]}
    assert bridge.observe(task_id=task_id, run_id="run-1", session_id="session-1", attempt=1, pending=[seed]) == {}
    # Polling the same waiting question does not rewrite Git history.
    head = git(store.root, "rev-parse", "HEAD")
    assert bridge.observe(task_id=task_id, run_id="run-1", session_id="session-1", attempt=1, pending=[seed]) == {}
    assert git(store.root, "rev-parse", "HEAD") == head

    panel_store = clone()
    panel = AgentQuestionsStore(panel_store)
    [waiting] = panel.list(task_id)
    assert waiting["status"] == "waiting" and waiting["run_id"] == "run-1"
    assert waiting["attempt"] == 1 and waiting["session_id"] == "session-1"
    assert waiting["questions"][0]["options"][0]["label"] == "订单"
    assert "top-secret-123" not in json.dumps(waiting, ensure_ascii=False)

    answers = [{"id": "scope", "selected": ["订单"], "custom": "密码 token=mySecret9876 只处理最近三天"}]
    saved = panel.answer(task_id, waiting["id"], "request-1", answers)
    assert saved["status"] == "answered" and saved["answers"][0]["selected"] == ["订单"]
    assert saved["answered_by"] == "human"
    assert "mySecret9876" not in saved["answers"][0]["custom"]
    # Lost acknowledgement: same request id returns the same answer, different id conflicts.
    assert panel.answer(task_id, waiting["id"], "request-1", answers) == saved
    with pytest.raises(ConflictError):
        panel.answer(task_id, waiting["id"], "request-2", answers)

    ready = bridge.observe(task_id=task_id, run_id="run-1", session_id="session-1", attempt=1, pending=[seed])
    assert [row["id"] for row in ready.values()] == [waiting["id"]]
    row = ready["ask-1"]
    bridge.ack(task_id, row)
    assert bridge.observe(task_id=task_id, run_id="run-1", session_id="session-1", attempt=1, pending=[seed]) == {}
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
    assert ready == {}  # The host no longer advertises this call; do not POST.
    assert panel.get(task_id, waiting["id"], sync=True)["status"] == "answered"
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
        runner._answer_client.request = lambda *a, _reply=reply, **kw: _reply
        assert runner._answer_question("run-1", row, receipt="test-receipt") == expected, status
    assert any("已停止重试" in line for line in emitted)


def test_runner_timer_pauses_and_posts_the_existing_native_answer(setup, monkeypatch):
    store, task, clone = setup
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dsh-handoff-studio" / "engine"))
    from handoff_studio import runner as runner_module
    from handoff_studio.runner import DshAgentRunner
    task_id = task["id"]
    bridge = AgentQuestionBridge(store, notify=lambda *_, **__: {"status": "pending"})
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
    runner._answer_client.request = request
    monkeypatch.setattr(runner_module.time, "sleep", lambda _s: None)
    # First observation publishes the pending call. The frontend agent replies before the third poll.
    class Clock:
        def __init__(self): self.value = 0.0
        def monotonic(self): return self.value
        def sleep(self, _s):
            self.value += 1.1
            waiting = AgentQuestionsStore(clone()).list(task_id)
            if waiting and waiting[0]["status"] == "waiting":
                panel.answer(task_id, waiting[0]["id"], "req-native", [{"id": "scope", "selected": ["订单", "退款"], "custom": ""}], source="agent")
    clock = Clock()
    monkeypatch.setattr(runner_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(runner_module.time, "sleep", clock.sleep)
    ret = runner._poll
    runner._poll = lambda run, after: (setattr(clock, "value", clock.value + 0.02), ret(run, after))[1]
    emitted = []
    runner.on_event = emitted.append
    outcome, failure, logs = runner._run_once(Path(store.root), "perform task", task_id=task_id, attempt=1, cancel_event=threading.Event(), target={"model": "m", "provider": "p"}, deadline=0.01, allow_resume=False)
    assert outcome.status == "completed" and failure is None
    assert len(sent) == 1
    assert sent[0].pop("receipt")
    assert sent == [{"id": "call-1", "answers": [{"id": "scope", "selected": ["订单", "退款"], "custom": ""}]}]
    record = AgentQuestionsStore(clone()).list(task_id)[0]
    assert record["status"] == "delivered" and record["session_id"] == "session-native"
    assert record["answered_by"] == "agent"
    assert any("已收到前端回答" in line for line in emitted)


def test_task_prompt_does_not_treat_agent_reply_as_user_authorization(tmp_path, monkeypatch):
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "dsh-handoff-studio" / "engine"))
    from handoff_studio.runner import DshAgentRunner
    from handoff.codex_runner import CodexOutcome

    runner = DshAgentRunner(bridge_url="http://127.0.0.1:1/handoff-studio", token="t", timeout_seconds=60, model="m", provider="p")
    runner.question_bridge = AgentQuestionBridge()
    prompts = []

    def run_once(worktree, prompt, **kwargs):
        prompts.append(prompt)
        return CodexOutcome(status="completed", result={}, message=None, run_id="r", cli_version="test", duration_seconds=0), None, []

    runner._run_once = run_once
    out = runner.run(tmp_path, "normal task", task_id="test", attempt=1)
    assert out.status == "completed"
    assert "可能来自前端 Agent，也可能来自人工" in prompts[0]
    assert "不是操作者身份或审批的证明" in prompts[0]


ANSWER = [{"id": "scope", "selected": ["订单"]}]


def publish(store, task, *, notify, run="run-auto"):
    bridge = AgentQuestionBridge(store, notify=notify)
    args = dict(task_id=task["id"], run_id=run, session_id="session-native", attempt=task["attempt"],
                pending=[{"id": "ask-native", "questions": [QUESTION]}])
    bridge.observe(**args)
    return bridge, args


def test_shared_question_is_durable_before_notification(setup):
    store, task, clone = setup
    notices = []

    def notify(current_task, base, question_id, *, deadline_at):
        # Another clone can read it immediately, without the backend process.
        saved = AgentQuestionsStore(clone()).get(task["id"], question_id)
        assert saved["response_mode"] == "agent" and saved["agent_deadline_at"] == deadline_at
        assert base == git(store.root, "rev-parse", "HEAD")
        assert current_task["revision"] == task["revision"]
        notices.append(saved)
        return {"status": "pending"}

    bridge, args = publish(store, task, notify=notify)
    bridge.observe(**args)
    assert len(notices) == 1
    panel = AgentQuestionsStore(clone())
    row = panel.answer(task["id"], notices[0]["id"], "agent-req", ANSWER, source="agent")
    assert row["answered_by"] == "agent"
    assert panel.answer(task["id"], row["id"], "agent-req", ANSWER, source="agent") == row
    with pytest.raises(ConflictError):
        panel.answer(task["id"], row["id"], "agent-req", [{"id": "scope", "selected": ["退款"]}], source="agent")
    bridge.ack(task["id"], bridge.observe(**args)["ask-native"])
    assert panel.get(task["id"], row["id"], sync=True)["status"] == "delivered"


@pytest.mark.parametrize("mode", ["decline", "no_route", "timeout"])
def test_agent_fallback_keeps_panel_answerable(setup, monkeypatch, mode):
    store, task, clone = setup
    if mode == "timeout":
        monkeypatch.setattr("handoff.agent_questions.plus", lambda _: plus(-1))
    publish(store, task, notify=lambda *_, **__: {"status": "disabled" if mode == "no_route" else "pending"})
    panel = AgentQuestionsStore(clone())
    [row] = panel.list(task["id"])
    if mode == "decline":
        assert row["response_mode"] == "agent"
        row = panel.require_human(task["id"], row["id"])
    assert row["response_mode"] == "human" and row["status"] == "waiting"
    with pytest.raises(ConflictError):
        panel.answer(task["id"], row["id"], "late-agent", ANSWER, source="agent")
    saved = panel.answer(task["id"], row["id"], "human-answer", ANSWER)
    assert saved["answered_by"] == "human"


def test_concurrent_agent_and_panel_answer_only_first_wins(setup, monkeypatch):
    store, task, clone = setup
    publish(store, task, notify=lambda *_, **__: {"status": "pending"})
    a, b = AgentQuestionsStore(clone()), AgentQuestionsStore(clone())
    [row] = a.list(task["id"])
    gate = threading.Barrier(2, timeout=15)
    # Both writers start on the same Git tree; the loser must retry on the winner's tree.
    for peer in [a, b]:
        orig = peer.store._build_tree_commit
        def synchronized(*args, original=orig, **kwargs):
            gate.wait()
            return original(*args, **kwargs)
        monkeypatch.setattr(peer.store, "_build_tree_commit", synchronized)

    def submit(peer, source):
        try:
            return peer.answer(task["id"], row["id"], f"{source}-req", ANSWER, source=source)
        except ConflictError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        agent = pool.submit(submit, a, "agent")
        human = pool.submit(submit, b, "human")
        accepted = [r for r in (agent.result(), human.result()) if r is not None]
    assert len(accepted) == 1
    [final] = AgentQuestionsStore(clone()).list(task["id"])
    assert final == accepted[0] and final["status"] == "answered"


def test_old_attempt_and_cancelled_task_reject_answers(setup):
    store, task, clone = setup
    publish(store, task, notify=lambda *_, **__: {"status": "pending"})
    panel = AgentQuestionsStore(clone())
    [old] = panel.list(task["id"])
    store.release_lease(task["id"], actor=Actor("user", "test"), reason="test retry")
    current = start_attempt(store, task["id"])
    assert panel.get(task["id"], old["id"], sync=True)["status"] == "expired"
    with pytest.raises(ConflictError):
        panel.answer(task["id"], old["id"], "from-old-card", ANSWER)
    publish(store, current, notify=lambda *_, **__: {"status": "pending"}, run="run-next")
    [_, active] = panel.list(task["id"], sync=True)
    store.transition(task["id"], "cancelled", expected_revision=current["revision"], summary="cancel")
    with pytest.raises(ConflictError):
        panel.answer(task["id"], active["id"], "after-cancel", ANSWER, source="agent")


def test_agent_cli_requires_original_session_and_persists_answer(setup, monkeypatch):
    store, task, clone = setup
    publish(store, task, notify=lambda *_, **__: {"status": "pending"})
    local = clone()
    [row] = AgentQuestionsStore(local).list(task["id"])
    original = "session-10818e27-1fbf-4dba-8749-a6f421883c87"
    sessions = FrontendSessions(local.config.notifications.session_path(local.root))
    sessions.register(task["id"], thread_id=original, workspace=local.root, executor="dsh", create_only=True)
    monkeypatch.setattr(cli, "detect_source_repo", lambda *_: task["source"]["repo"])
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("DSH_SESSION_ID", raising=False)
    args = SimpleNamespace(task_id=task["id"], question_id=row["id"], answer_stdin=False, human=False)
    assert cli.cmd_agent_question(args, local.config)["question"]["id"] == row["id"]
    args.answer_stdin = True
    with pytest.raises(SchemaError, match="原前端会话"):
        cli.cmd_agent_question(args, local.config)
    monkeypatch.setenv("DSH_SESSION_ID", original + "-other")
    with pytest.raises(SchemaError, match="原前端会话"):
        cli.cmd_agent_question(args, local.config)
    monkeypatch.setenv("DSH_SESSION_ID", original)
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(ANSWER).encode())))
    assert cli.cmd_agent_question(args, local.config)["question"]["answered_by"] == "agent"
    assert AgentQuestionsStore(clone()).get(task["id"], row["id"])["status"] == "answered"



def test_starting_new_run_in_same_attempt_fences_old_questions(setup):
    store, task, clone = setup
    old, old_params = publish(store, task, notify=lambda *_, **__: {"status": "pending"}, run="old-run")
    qstore = AgentQuestionsStore(clone())
    [stale] = qstore.list(task["id"])
    fresh = AgentQuestionBridge(store, notify=lambda *_, **__: {"status": "pending"})
    fresh.begin(task["id"], "new-run", task["attempt"])
    with pytest.raises(ConflictError):
        qstore.answer(task["id"], stale["id"], "old-request", ANSWER, source="agent")
    assert old.observe(**old_params) == {}
    # A freshly reconstructed observer of the old run cannot take the fence back either.
    zombie = AgentQuestionBridge(store)
    assert zombie.observe(**old_params) == {}
    assert fresh.observe(**dict(old_params, run_id="new-run")) == {}
    [before, after] = qstore.list(task["id"], sync=True)
    assert before["status"] == "expired" and after["run_id"] == "new-run" and after["status"] == "waiting"


def test_agent_cli_rechecks_binding_after_stdin(setup, monkeypatch):
    store, task, clone = setup
    publish(store, task, notify=lambda *_, **__: {"status": "pending"})
    local = clone()
    [row] = AgentQuestionsStore(local).list(task["id"])
    sessions = FrontendSessions(local.config.notifications.session_path(local.root))
    sessions.register(task["id"], thread_id="session-before", workspace=local.root, executor="dsh", create_only=True)
    monkeypatch.setattr(cli, "detect_source_repo", lambda *_: task["source"]["repo"])
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setenv("DSH_SESSION_ID", "session-before")

    class RevokesDuringRead:
        def read(self, _limit):
            sessions.update_thread(task["id"], "session-after")
            return json.dumps(ANSWER).encode()

    args = SimpleNamespace(task_id=task["id"], question_id=row["id"], answer_stdin=True, human=False)
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(buffer=RevokesDuringRead()))
    with pytest.raises(SchemaError, match="原前端会话"):
        cli.cmd_agent_question(args, local.config)
    assert AgentQuestionsStore(clone()).get(task["id"], row["id"])["status"] == "waiting"


def test_git_receipt_is_retried_even_after_the_run_ends(setup, monkeypatch):
    store, task, clone = setup
    bridge, params = publish(store, task, notify=lambda *_, **__: {"status": "pending"})
    panel = AgentQuestionsStore(clone())
    [row] = panel.list(task["id"])
    panel.answer(task["id"], row["id"], "request-receipt", ANSWER)
    ready = bridge.observe(**params)["ask-native"]

    def offline(*_args):
        raise StoreSyncError("temporary Git failure")

    with monkeypatch.context() as patch:
        patch.setattr(bridge.questions, "confirm_receipts", offline)
        bridge.ack(task["id"], ready)
        assert bridge.observe(**dict(params, pending=[])) == {}
        bridge.finish(task["id"], params["run_id"])
    assert panel.get(task["id"], row["id"], sync=True)["status"] == "answered"

    # Git comes back after the run and its original observer is gone.
    spool = AgentQuestionReceipts(store)
    [receipt] = spool.pending()
    assert receipt["run_id"] == params["run_id"] and "answers" not in receipt
    spool.reconcile(AgentQuestionsStore(store))
    spool.reconcile(AgentQuestionsStore(store))
    assert spool.pending() == []
    recovered = panel.get(task["id"], row["id"], sync=True)
    assert recovered["status"] == "delivered" and recovered["delivered_at"] == receipt["delivered_at"]
