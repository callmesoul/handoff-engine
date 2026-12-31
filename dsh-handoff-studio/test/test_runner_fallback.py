"""候选模型链：主模型额度用尽时按顺序换下一个。

为什么这组测试值得存在：换模型这件事很容易写成「失败就换下一个」，但那样
会把「任务本身做错了」也拖成好几次重跑，还把 agent 的产物丢掉。真正的规则
窄得多——只有**换个模型就可能好转**的失败才换。规则写错的表现不在运行器里，
而是任务列表上一条本该失败的记录变成了成功/或者一单任务跑了两小时。

不起 DSH：`_start/_poll` 用假实现替掉，只验证「按什么顺序、带什么参数、
什么情况下停」。
"""

from __future__ import annotations

import json
import os
import sys
import threading
from http.client import RemoteDisconnected
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest


def _repo_root() -> Path:
    override = os.environ.get("HANDOFF_ROOT", "").strip()
    if override:
        return Path(override)
    for candidate in Path(__file__).resolve().parents:
        if (candidate / "config" / "repositories.yaml").is_file():
            return candidate
    return Path(__file__).resolve().parents[2]


ENGINE_SRC = Path(__file__).resolve().parents[1].parent / "src"
ENGINE_DIR = Path(__file__).resolve().parents[1] / "engine"
for extra in (str(ENGINE_SRC), str(ENGINE_DIR)):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from handoff_studio import runner as runner_module  # noqa: E402
from handoff_studio.runner import (  # noqa: E402
    DEFAULT_RUN_TIMEOUT_SECONDS,
    DshAgentRunner,
    FALLBACK_FAILURE_CODES,
    can_fall_back,
    describe_failure,
)
from handoff import acceptance_report  # noqa: E402

COMPLETED = json.dumps(
    {
        "status": "completed",
        "summary": "done",
        "changed_paths": ["a.py"],
        "tests": [],
        "migration_required": False,
        "risks": [],
        "notes": "",
        "commit_message": "feat: a",
        "report": None,
    }
)
BLOCKED = json.dumps(
    {
        "status": "blocked",
        "summary": "cannot finish",
        "changed_paths": [],
        "tests": [],
        "migration_required": False,
        "risks": [],
        "notes": "blocked on missing spec",
        "commit_message": "wip: partial",
        "report": None,
    }
)
SCHEMA_INVALID = json.dumps(
    {
        # ho-20261228-0KCKJXKT 的真实自创形状：活干完了，但上下文压缩把输出
        # 契约折掉后，模型在最终消息里编了一套顶层字段
        "status": "completed",
        "task": "ho-1",
        "attempt": 1,
        "changes": ["a.py"],
        "verification": "tests pass",
        "acceptance": [],
        "openapi_consistency": True,
    }
)

REPORT_REQUIRED_PROMPT = (
    "Implement feature\n\n"
    "# 共享验收报告（与自动检查独立）\n"
    "本任务必须提供共享报告，要求：写明脱敏结论、证据与限制。\n\n"
    "# 输出\n最后一条消息必须是符合给定 JSON Schema 的对象。\n"
)
REPORT_BODY = "# 结论\n已完成实现。\n\n# 证据\n- 测试通过\n\n# 限制\n- 尚未部署验证"


def _result_text(*, report, tests=None):
    return json.dumps(
        {
            "status": "completed",
            "summary": "done",
            "changed_paths": ["a.py"],
            "tests": tests or [],
            "migration_required": False,
            "risks": [],
            "notes": "",
            "commit_message": "feat: a",
            "report": report,
        },
        ensure_ascii=False,
    )


SCHEMA_INVALID_WITH_REPORT = _result_text(
    report=REPORT_BODY,
    tests=[{"name": "x" * 201, "status": "passed", "output": "ok"}],
)
COMPLETED_WITH_REPORT = _result_text(report=REPORT_BODY)


class FakeBridge:
    """替掉 HTTP 那一层：按脚本回答每次 run，并记下每次派单的请求体。"""

    def __init__(self, script: list[dict]):
        # 每个元素是「这一次 run 的最终 payload」，按顺序消费
        self.script = list(script)
        self.starts: list[dict] = []
        self.polls: list[str] = []
        # 每次 _start 前 runner.resume_session 的值（由 make_runner 记录）
        self.resume_ids: list[str | None] = []

    def start(self, worktree, prompt, *, task_id, attempt, request_id, target=None, reuse_session=True):
        # 这层只关心「派给谁」：模型/provider 与是否允许接续上次会话
        self.starts.append(
            {
                "request_id": request_id,
                "prompt": prompt,
                "model": target.get("model") if target else None,
                "provider": target.get("provider") if target else None,
                "effort": target.get("effort") if target else None,
                "reuse_session": reuse_session,
            }
        )
        resume_id = self.resume_ids[-1] if self.resume_ids else None
        # 模拟真实宿主：带上 resumeSessionId 就在同一会话里继续
        session_id = resume_id if reuse_session and resume_id else f"session-{len(self.starts)}"
        return {"runId": f"run-{len(self.starts)}", "sessionId": session_id}

    def poll(self, run: str, after: int, *, answer_receipts=()) -> dict:
        self.polls.append(run)
        payload = dict(self.script.pop(0)) if self.script else {"phase": "finished"}
        payload.setdefault("phase", "finished")
        payload.setdefault("logs", [])
        payload.setdefault("cursor", after)
        return payload


def make_runner(bridge: FakeBridge, *, model="m1", provider="p1", effort=None, fallbacks=None):
    runner = DshAgentRunner(
        bridge_url="http://127.0.0.1:1/handoff-studio",
        token="t",
        timeout_seconds=60,
        model=model,
        provider=provider,
        effort=effort,
        fallbacks=fallbacks,
    )
    def start_with_resume(worktree, prompt, **kwargs):
        bridge.resume_ids.append(runner.resume_session)
        return bridge.start(worktree, prompt, **kwargs)

    runner._start = start_with_resume  # noqa: SLF001 - 测试替身
    runner._poll = bridge.poll  # noqa: SLF001
    runner._cancel = lambda run: None  # noqa: SLF001
    runner._version = "test"  # noqa: SLF001 - 别去打 HTTP
    return runner


class FakeQuestions:
    def __init__(self, events, *, on_observe=lambda: None):
        self.events = events
        self.on_observe = on_observe
        self.answers = {
            call: {"id": f"row-{call}", "remote_id": call, "answers": [{"id": "scope", "selected": ["yes"]}]}
            for call in ("first", "second")
        }

    def begin(self, task_id, run_id, attempt):
        self.events.append(("begin", task_id, run_id, attempt))

    def observe(self, **_kwargs):
        self.events.append("observe")
        self.on_observe()
        return self.answers

    def ack(self, task_id, row):
        self.events.append(("ack", task_id, row["remote_id"]))

    def discard(self, row):
        self.events.append(("discard", row["remote_id"]))

    def finish(self, task_id, run_id):
        self.events.append(("finish", task_id, run_id))


@pytest.mark.parametrize("cancel_when", ["poll", "observe", "first_post"])
def test_question_runner_checks_cancellation_at_each_delivery_boundary(tmp_path, cancel_when):
    runner = make_runner(FakeBridge([]))
    cancel = threading.Event()
    events = []
    runner.question_bridge = FakeQuestions(events, on_observe=cancel.set if cancel_when == "observe" else lambda: None)
    runner._cancel = lambda run: events.append(("cancel", run))

    def poll(run, *, after):
        events.append("poll")
        if events.count("poll") > 1:
            return {"phase": "finished", "questions": [{"id": "second"}], "text": COMPLETED}
        if cancel_when == "poll":
            cancel.set()
        return {"phase": "running", "questions": [{"id": "first"}, {"id": "second"}]}

    def answer(run, row, *, receipt):
        events.append(("answer", row["remote_id"]))
        cancel.set()
        return "delivered"

    runner._poll = poll
    runner._answer_question = answer
    result = runner.run(tmp_path, "prompt", task_id="task", attempt=1, cancel_event=cancel)

    expected = [("begin", "task", "run-1", 1), "poll"]
    if cancel_when != "poll":
        expected.append("observe")
    if cancel_when == "first_post":
        expected.extend([("answer", "first"), ("ack", "task", "first")])
    expected.extend([("cancel", "run-1"), "poll", ("finish", "task", "run-1")])
    assert result.status == "failed"
    assert events == expected


@pytest.mark.parametrize("timeout_when", ["poll", "observe", "host"])
def test_question_runner_does_not_post_after_timeout(tmp_path, monkeypatch, timeout_when):
    tick = 0.0

    def expire():
        nonlocal tick
        tick = 61.0

    monkeypatch.setattr(runner_module, "time", SimpleNamespace(monotonic=lambda: tick, sleep=lambda _seconds: None))
    runner = make_runner(FakeBridge([]))
    events = []
    runner.question_bridge = FakeQuestions(events, on_observe=expire if timeout_when == "observe" else lambda: None)
    runner._cancel = lambda run: events.append(("cancel", run))
    runner._answer_question = lambda *_args, **_kwargs: pytest.fail("must not post after timeout")

    def poll(run, *, after):
        if timeout_when == "host":
            return {"phase": "finished", "timedOut": True, "questions": [{"id": "first"}]}
        if timeout_when == "poll":
            expire()
        # An answered row from a previous poll is still returned by observe if
        # the native id disappears. Without pending questions, time keeps moving.
        return {"phase": "finished" if ("cancel", run) in events else "running"}

    runner._poll = poll
    result = runner.run(tmp_path, "prompt", task_id="task", attempt=1)

    assert result.status == "timed_out"
    expected = [("begin", "task", "run-1", 1)]
    if timeout_when == "observe":
        expected.append("observe")
    if timeout_when != "host":
        expected.append(("cancel", "run-1"))
    assert events == [*expected, ("finish", "task", "run-1")]


@pytest.mark.parametrize("terminal", ["finished", "cancelled", "timedOut"])
def test_question_runner_reconciles_lost_http_ack_without_terminal_post(tmp_path, monkeypatch, terminal):
    monkeypatch.setattr(runner_module, "_POLL_INTERVAL", 0)
    runner = make_runner(FakeBridge([]))
    del runner._poll  # Use the actual HTTP poll method with the fake client below.
    events = []
    cancel = threading.Event()
    bridge = FakeQuestions(events)
    del bridge.answers["second"]
    runner.question_bridge = bridge
    runner._cancel = lambda run: events.append(("cancel", run))
    token = None

    def request(method, url, **kwargs):
        nonlocal token
        if method == "POST":
            assert token is None, "terminal reconciliation must not resend an answer"
            assert url.endswith("/answer")
            assert kwargs["max_redirects"] == 0
            body = json.loads(kwargs["body"])
            assert body["id"] == "first"
            token = body["receipt"]
            events.append("lost response")
            if terminal == "cancelled":
                cancel.set()
            raise RemoteDisconnected("host accepted the answer but response was lost")
        if token is None:
            body = {"phase": "running", "questions": [{"id": "first"}]}
        else:
            assert parse_qs(urlsplit(url).query)["answerReceipt"] == [token]
            events.append("terminal poll")
            body = {"phase": "finished", "text": COMPLETED, "answerReceipts": [token], "timedOut": terminal == "timedOut"}
        return SimpleNamespace(status=200, body=json.dumps(body))

    assert runner._answer_client.retries == 0
    runner._client = runner._answer_client = SimpleNamespace(request=request)
    result = runner.run(tmp_path, "prompt", task_id="task", attempt=1, cancel_event=cancel)

    expected = [("begin", "task", "run-1", 1), "observe", "lost response"]
    if terminal == "cancelled":
        expected.append(("cancel", "run-1"))
    expected.extend(["terminal poll", ("ack", "task", "first"), ("finish", "task", "run-1")])
    assert events == expected
    assert result.status == {"finished": "completed", "cancelled": "failed", "timedOut": "timed_out"}[terminal]


def test_question_runner_retries_the_same_token_if_host_did_not_confirm(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_module, "_POLL_INTERVAL", 0)
    runner = make_runner(FakeBridge([]))
    del runner._poll  # Use the actual HTTP poll method with the fake client below.
    events = []
    bridge = FakeQuestions(events)
    del bridge.answers["second"]
    runner.question_bridge = bridge
    attempts = []

    def request(method, url, **kwargs):
        if method == "POST":
            attempts.append(json.loads(kwargs["body"]))
            return SimpleNamespace(status=503 if len(attempts) == 1 else 200)
        if len(attempts) < 2:
            if attempts:
                assert parse_qs(urlsplit(url).query)["answerReceipt"] == [attempts[0]["receipt"]]
            return SimpleNamespace(status=200, body=json.dumps({"phase": "running", "questions": [{"id": "first"}]}))
        return SimpleNamespace(status=200, body=json.dumps({"phase": "finished", "text": COMPLETED}))

    assert runner._answer_client.retries == 0
    runner._client = runner._answer_client = SimpleNamespace(request=request)
    result = runner.run(tmp_path, "prompt", task_id="task", attempt=1)

    assert result.status == "completed"
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert events == [("begin", "task", "run-1", 1), "observe", "observe", ("ack", "task", "first"),
                      ("finish", "task", "run-1")]


# -- 失败码分类 --------------------------------------------------------------


def test_quota_and_rate_limit_are_fallback_reasons():
    for code in ("QUOTA", "ACCOUNT_QUOTA", "RATE_LIMIT"):
        assert can_fall_back({"code": code, "message": ""}) is True, code


def test_a_task_level_problem_does_not_trigger_a_fallback():
    # 内容被拒 / 请求非法 / 被取消：换个模型只会把一次明确的失败拖成好几次
    for code in ("CONTENT_REFUSED", "INVALID_REQUEST", "ABORTED", "INVALID_ADAPTER_IRRELEVANT"):
        assert can_fall_back({"code": code, "message": ""}) is False, code


def test_unknown_code_falls_back_on_message_markers_only():
    assert can_fall_back({"code": "UNKNOWN", "message": "429 Too Many Requests"}) is True
    assert can_fall_back({"code": "UNKNOWN", "message": "当前模型额度已用尽"}) is True
    assert can_fall_back({"code": "UNKNOWN", "message": "tool read failed"}) is False
    # 拿不到 code 也没有可识别措辞：宁可不换
    assert can_fall_back({"code": "UNKNOWN", "message": ""}) is False


def test_http_statuses_that_mean_this_route_is_closed():
    assert can_fall_back({"code": "UNKNOWN", "message": "", "status": 429}) is True
    assert can_fall_back({"code": "UNKNOWN", "message": "", "status": 402}) is True
    assert can_fall_back({"code": "UNKNOWN", "message": "", "status": 500}) is False


def test_no_failure_never_falls_back():
    assert can_fall_back(None) is False
    assert can_fall_back({}) is False


def test_describe_failure_is_readable():
    assert describe_failure({"code": "QUOTA", "message": "no balance"}) == "额度用尽：no balance"
    assert describe_failure({"code": "RATE_LIMIT", "message": "", "status": 429}) == "被限流（HTTP 429）"
    assert describe_failure({"code": "SOMETHING_NEW", "message": ""}) == "SOMETHING_NEW"
    assert describe_failure(None) == ""


def test_the_code_list_covers_what_dsh_actually_raises():
    # 这几个是 dsh-llm 的 LLM_FAILURE_CODES 里与「模型当前用不了」相关的条目；
    # 它们从清单里掉出去，额度耗尽就不再触发换模型了。
    for code in ("QUOTA", "ACCOUNT_QUOTA", "RATE_LIMIT", "AUTH", "UNKNOWN_MODEL", "MODEL_UNSUPPORTED"):
        assert code in FALLBACK_FAILURE_CODES, code


# -- 链的构造 ----------------------------------------------------------------


def test_model_chain_dedupes_and_keeps_order():
    runner = DshAgentRunner(
        bridge_url="http://127.0.0.1:1/handoff-studio",
        token="t",
        model="m1",
        provider="p1",
        effort="high",
        fallbacks=[
            # 与主模型重复：不能因此多跑一遍
            {"provider": "p1", "model": "m1", "effort": "high"},
            {"provider": "p2", "model": "m2", "effort": None},
            # 同 model 不同 provider 是**两条**路，必须都保留
            {"provider": "p3", "model": "m2", "effort": "max"},
            {"provider": None, "model": "", "effort": None},
        ],
    )
    assert runner.model_chain() == [
        {"provider": "p1", "model": "m1", "effort": "high"},
        {"provider": "p2", "model": "m2", "effort": None},
        {"provider": "p3", "model": "m2", "effort": "max"},
    ]


# -- 执行 --------------------------------------------------------------------


def test_a_quota_failure_moves_to_the_next_candidate():
    bridge = FakeBridge(
        [
            {
                "phase": "finished",
                "text": "",
                "failure": {"code": "QUOTA", "message": "quota exhausted", "status": 402},
            },
            {"phase": "finished", "text": COMPLETED},
        ]
    )
    runner = make_runner(bridge, model="m1", fallbacks=[{"provider": "p2", "model": "m2"}])
    outcome = runner.run(Path("."), "do it", task_id="ho-1", attempt=1)

    assert outcome.status == "completed"
    assert outcome.result is not None
    # 两次派单：先主模型，再候选
    assert [body["model"] for body in bridge.starts] == ["m1", "m2"]
    assert [body["provider"] for body in bridge.starts] == ["p1", "p2"]


def test_a_fallback_continues_in_the_failed_models_session():
    """额度用尽换备用模型时，必须在原来那条 DSH 会话里继续，而不是新开一条。"""
    bridge = FakeBridge(
        [
            {"phase": "finished", "text": "", "failure": {"code": "ACCOUNT_QUOTA", "message": ""}},
            {"phase": "finished", "text": COMPLETED},
        ]
    )
    runner = make_runner(bridge, model="m1", fallbacks=[{"provider": "p2", "model": "m2"}])
    runner.resume_session = "session-old"
    outcome = runner.run(Path("."), "do it", task_id="ho-1", attempt=2)

    assert outcome.status == "completed"
    # 两次都在同一会话里：host 侧用 model.select 把会话切到备用模型
    assert bridge.starts[0]["reuse_session"] is True
    assert bridge.starts[1]["reuse_session"] is True
    assert bridge.resume_ids == ["session-old", "session-old"]


def test_a_fallback_on_a_fresh_session_stays_in_that_session():
    """本轮新开的会话，主模型额度用尽后备用模型也接着这条会话跑。"""
    bridge = FakeBridge(
        [
            {"phase": "finished", "text": "", "failure": {"code": "QUOTA", "message": "no balance"}},
            {"phase": "finished", "text": COMPLETED},
        ]
    )
    runner = make_runner(bridge, model="m1", fallbacks=[{"provider": "p2", "model": "m2"}])
    outcome = runner.run(Path("."), "do it", task_id="ho-1", attempt=1)

    assert outcome.status == "completed"
    assert bridge.resume_ids == [None, "session-1"]
    assert [body["model"] for body in bridge.starts] == ["m1", "m2"]


def test_all_candidates_exhausted_reports_every_reason():
    bridge = FakeBridge(
        [
            {"phase": "finished", "text": "", "failure": {"code": "QUOTA", "message": "no balance"}},
            {"phase": "finished", "text": "", "failure": {"code": "RATE_LIMIT", "message": "too fast", "status": 429}},
        ]
    )
    runner = make_runner(bridge, model="m1", fallbacks=[{"provider": "p2", "model": "m2"}])
    outcome = runner.run(Path("."), "do it", task_id="ho-1", attempt=1)

    assert outcome.status == "invalid_output"
    # 每个模型为什么不行都要写出来，否则面板上只剩「没有结构化结果」
    assert "额度用尽" in outcome.message
    assert "被限流" in outcome.message
    assert "p1/m1" in outcome.message
    assert "p2/m2" in outcome.message


def test_a_task_level_failure_stops_immediately():
    """agent 自己报 blocked 是有效结果：不能当成模型失败再换一个。"""
    bridge = FakeBridge([{"phase": "finished", "text": BLOCKED}])
    runner = make_runner(bridge, model="m1", fallbacks=[{"provider": "p2", "model": "m2"}])
    outcome = runner.run(Path("."), "do it", task_id="ho-1", attempt=1)

    assert outcome.status == "blocked"
    assert len(bridge.starts) == 1


def test_content_refusal_does_not_switch_models():
    bridge = FakeBridge(
        [
            {
                "phase": "finished",
                "text": "",
                "failure": {"code": "CONTENT_REFUSED", "message": "refused", "status": 400},
            }
        ]
    )
    runner = make_runner(bridge, model="m1", fallbacks=[{"provider": "p2", "model": "m2"}])
    outcome = runner.run(Path("."), "do it", task_id="ho-1", attempt=1)

    assert outcome.status == "invalid_output"
    assert len(bridge.starts) == 1, "a refused request must not be retried on another model"


def test_a_timeout_does_not_switch_models():
    """超时是时间预算问题：换模型只会再花一倍时间。"""
    bridge = FakeBridge([{"phase": "finished", "text": "", "failure": None}])
    runner = make_runner(bridge, model="m1", fallbacks=[{"provider": "p2", "model": "m2"}])
    # 负数让「时间预算已用完」在第一轮轮询前就成立，测试不依赖时钟精度
    runner.timeout_seconds = -1
    outcome = runner.run(Path("."), "do it", task_id="ho-1", attempt=1)

    assert outcome.status == "timed_out"
    assert len(bridge.starts) == 1


# -- 轮询瞬时失败 ------------------------------------------------------------


class FlakyBridge(FakeBridge):
    """按脚本在指定次序上抛通信错误，模拟宿主事件循环被占住的那一拍。"""

    def __init__(self, script, *, fail_at, error="请求失败 ...: timed out"):
        super().__init__(script)
        self.fail_at = set(fail_at)
        self.error = error
        self.attempts = 0

    def poll(self, run: str, after: int) -> dict:
        self.attempts += 1
        if self.attempts in self.fail_at:
            from handoff.errors import ExecutionError

            raise ExecutionError(self.error)
        return super().poll(run, after)


def test_a_single_poll_timeout_does_not_kill_the_run():
    """单次轮询超时不是 run 失败。

    这是真机踩到的坑：agent 跑长命令时宿主事件循环被占住，一个轮询请求卡住十
    几秒，旧实现立刻把整轮判成「DSH 执行器通信失败」——而 agent 还在改工作区，
    候选链还被这个假失败白白消耗一格。
    """
    bridge = FlakyBridge(
        [
            {"phase": "running", "logs": ["▶ 第 1 轮开始"], "cursor": 1},
            {"phase": "finished", "text": COMPLETED},
        ],
        fail_at={1},
    )
    runner = make_runner(bridge, model="m1")
    outcome = runner.run(Path("."), "do it", task_id="ho-1", attempt=1)

    assert outcome.status == "completed", outcome.message
    # 这一轮没有被当成失败，也没有被换模型
    assert len(bridge.starts) == 1


def test_a_poll_timeout_is_retried_not_treated_as_a_model_failure():
    """瞬时轮询失败不能触发换模型：那不是模型的问题。"""
    bridge = FlakyBridge(
        [{"phase": "finished", "text": COMPLETED}],
        fail_at={1, 2},
    )
    runner = make_runner(bridge, model="m1", fallbacks=[{"provider": "p2", "model": "m2"}])
    outcome = runner.run(Path("."), "do it", task_id="ho-1", attempt=1)

    assert outcome.status == "completed"
    assert len(bridge.starts) == 1, "a transport hiccup must not consume a fallback slot"


def test_a_persistent_transport_failure_still_fails_the_run():
    """通路真的断了（宿主重启/端口换了）时，不能无限重试。"""
    bridge = FlakyBridge(
        [{"phase": "finished", "text": COMPLETED}],
        fail_at=set(range(1, 100)),
    )
    runner = make_runner(bridge, model="m1", fallbacks=[{"provider": "p2", "model": "m2"}])
    outcome = runner.run(Path("."), "do it", task_id="ho-1", attempt=1)

    assert outcome.status == "failed"
    assert "通信失败" in outcome.message
    # 断的是通路，不是模型：不该去换候选
    assert len(bridge.starts) == 1


def test_no_fallbacks_keeps_the_old_single_attempt_behaviour():
    bridge = FakeBridge([{"phase": "finished", "text": COMPLETED}])
    runner = make_runner(bridge, model="m1")
    outcome = runner.run(Path("."), "do it", task_id="ho-1", attempt=1)

    assert outcome.status == "completed"
    assert len(bridge.starts) == 1
    assert bridge.starts[0]["model"] == "m1"


def test_a_completed_run_without_a_fallback_still_returns_its_logs(tmp_path):
    """日志不能因为「这次没换模型」就丢掉：面板的「执行日志」靠它。

    以前每轮自己写日志文件；改成整条链共用一个文件后，成功路径也必须把这一轮
    的日志一起交回去，否则日志文件会变成空的。
    """
    bridge = FakeBridge(
        [
            {
                "phase": "finished",
                "text": COMPLETED,
                "logs": ["▶ 第 1 轮开始", "🔧 bash ls"],
                "cursor": 2,
            }
        ]
    )
    runner = make_runner(bridge, model="m1")
    runner.log_dir = tmp_path
    outcome = runner.run(tmp_path, "do it", task_id="ho-log", attempt=1)

    assert outcome.status == "completed"
    assert outcome.log_path is not None
    written = Path(outcome.log_path).read_text(encoding="utf-8").strip().splitlines()
    assert any("第 1 轮开始" in line for line in written)
    assert any("bash" in line for line in written)


def test_fallback_logs_say_which_model_was_skipped():
    bridge = FakeBridge(
        [
            {"phase": "finished", "text": "", "failure": {"code": "QUOTA", "message": "no balance"}},
            {"phase": "finished", "text": COMPLETED},
        ]
    )
    runner = make_runner(bridge, model="m1", fallbacks=[{"provider": "p2", "model": "m2"}])
    lines: list[str] = []
    runner.on_event = lines.append
    runner.run(Path("."), "do it", task_id="ho-1", attempt=1)

    joined = "\n".join(lines)
    assert "p1/m1 不可用" in joined
    assert "换候选模型 2/2" in joined


def test_a_rejected_effort_retries_the_same_model_without_it():
    """档位被 provider 拒绝时,先按模型默认档位把同一个模型重试一次,再考虑换模型。

    宿主对不支持的档位是**整轮拒绝**(UNSUPPORTED_REASONING_EFFORT),不会退回默认
    档位;而那多半是目录快照与 provider 实际接受范围不一致,不是模型不可用。
    自动模式下直接换候选,等于把另一个 provider 的额度白白消耗在一件换档位就能
    解决的事情上(真机上任务还会直接判死,因为日志里只剩「没有结构化结果」)。
    """
    bridge = FakeBridge(
        [
            {
                "phase": "finished",
                "text": "",
                "failure": {
                    "code": "UNSUPPORTED_REASONING_EFFORT",
                    "message": 'model "m1" does not support reasoning effort "high"',
                },
            },
            {"phase": "finished", "text": COMPLETED},
        ]
    )
    runner = make_runner(
        bridge, model="m1", effort="high", fallbacks=[{"provider": "p2", "model": "m2"}]
    )
    lines: list[str] = []
    runner.on_event = lines.append
    outcome = runner.run(Path("."), "do it", task_id="ho-1", attempt=1)

    assert outcome.status == "completed"
    # 同一个模型两次:第一带档位,第二次不带;候选模型一次都没动
    assert [body["model"] for body in bridge.starts] == ["m1", "m1"]
    assert [body["effort"] for body in bridge.starts] == ["high", None]
    # 必须开新会话:档位是会话的持久选择,接续旧会话会把 high 带回来
    assert bridge.starts[1]["reuse_session"] is False
    assert any("不接受档位" in line for line in lines), lines


def test_a_rejected_effort_that_the_default_also_fails_still_moves_to_the_next_model():
    """去掉档位仍然失败,才算这个模型真的用不了:这时才换候选。"""
    bridge = FakeBridge(
        [
            {
                "phase": "finished",
                "text": "",
                "failure": {"code": "UNSUPPORTED_REASONING_EFFORT", "message": "no"},
            },
            {
                "phase": "finished",
                "text": "",
                "failure": {"code": "UNSUPPORTED_REASONING_EFFORT", "message": "no"},
            },
            {"phase": "finished", "text": COMPLETED},
        ]
    )
    runner = make_runner(
        bridge, model="m1", effort="high", fallbacks=[{"provider": "p2", "model": "m2"}]
    )
    outcome = runner.run(Path("."), "do it", task_id="ho-1", attempt=1)

    assert outcome.status == "completed"
    # 先同一个模型去掉档位重试,仍然不行才换候选:这一次候选才该被消耗
    assert [body["model"] for body in bridge.starts] == ["m1", "m1", "m2"]
    assert bridge.starts[2]["effort"] is None


# -- 时间预算 ----------------------------------------------------------------


def test_the_default_run_budget_is_twelve_hours():
    """默认预算必须是 12 小时，不是 1 小时。

    真机上出现过「DSH 执行超时（3600s）」：一单做到一半、agent 还在改工作区，
    Python 侧却因为 1 小时预算到了就放弃等待，那一轮的产物全部作废。这个断言
    把「默认值」本身钉住——它一旦被改回小时级，这组测试就会失败。
    """
    assert DEFAULT_RUN_TIMEOUT_SECONDS == 12 * 3600


def test_a_runner_built_without_an_explicit_budget_gets_twelve_hours():
    """不显式传 timeout_seconds 时用的就是 12 小时。"""
    runner = DshAgentRunner(bridge_url="http://127.0.0.1:1/handoff-studio", token="t")

    assert runner.timeout_seconds == 12 * 3600


# -- 结果契约修复（同会话续聊重发结果） ---------------------------------------


def test_invalid_shape_gets_one_same_session_repair_turn():
    """最终 JSON 形状不对时，向同一会话续聊一次要求重发，而不是作废整轮成果。"""
    bridge = FakeBridge(
        [
            {"phase": "finished", "text": SCHEMA_INVALID, "failure": None},
            {"phase": "finished", "text": COMPLETED, "failure": None},
        ]
    )
    runner = make_runner(bridge, model="m1")
    runner.timeout_seconds = 3600  # 预算余量必须够，续聊才允许发生
    outcome = runner.run(Path("."), "do it", task_id="ho-1", attempt=1)

    assert outcome.status == "completed"
    assert len(bridge.starts) == 2
    # 续聊必须接在同一个会话上，并且请求 id 可区分（不能撞第一次派单的 id）
    assert bridge.resume_ids == [None, "session-1"]
    assert bridge.starts[0]["reuse_session"] is True
    assert bridge.starts[1]["reuse_session"] is True
    assert bridge.starts[0]["request_id"] == "handoff-ho-1-1"
    assert bridge.starts[1]["request_id"] == "handoff-ho-1-1-repair"


def test_result_repair_is_attempted_only_once():
    bridge = FakeBridge(
        [
            {"phase": "finished", "text": SCHEMA_INVALID, "failure": None},
            {"phase": "finished", "text": SCHEMA_INVALID, "failure": None},
        ]
    )
    runner = make_runner(bridge, model="m1")
    runner.timeout_seconds = 3600
    outcome = runner.run(Path("."), "do it", task_id="ho-1", attempt=1)

    assert outcome.status == "invalid_output"
    assert "schema" in outcome.message
    assert len(bridge.starts) == 2, "契约修复最多一次，不得无限续聊"


def test_result_repair_needs_budget_headroom():
    """预算只剩不到修复余量时不续聊：直接按原样报 invalid_output。"""
    bridge = FakeBridge([{"phase": "finished", "text": SCHEMA_INVALID, "failure": None}])
    runner = make_runner(bridge, model="m1")
    # make_runner 默认 60 秒预算 < 180 秒余量，修复不应发生
    outcome = runner.run(Path("."), "do it", task_id="ho-1", attempt=1)

    assert outcome.status == "invalid_output"
    assert len(bridge.starts) == 1


def test_contract_repair_preserves_an_existing_required_report():
    """修复其他字段时不能把上一条已写好的共享验收报告丢掉（P2H6YQGJ）。"""
    bridge = FakeBridge(
        [
            {"phase": "finished", "text": SCHEMA_INVALID_WITH_REPORT, "failure": None},
            # 模拟按旧提示词把 report 填成 null 的修复回复：引擎仍应保留原报告。
            {"phase": "finished", "text": COMPLETED, "failure": None},
        ]
    )
    runner = make_runner(bridge, model="m1")
    runner.timeout_seconds = 3600
    outcome = runner.run(Path("."), REPORT_REQUIRED_PROMPT, task_id="ho-1", attempt=1)

    assert outcome.status == "completed"
    assert len(bridge.starts) == 2
    assert outcome.result["report"] == REPORT_BODY
    repair_prompt = bridge.starts[1]["prompt"]
    assert "本任务必须提供共享验收报告" in repair_prompt
    assert "不得写 null" in repair_prompt
    assert "没有报告时 report 写 null" not in repair_prompt
    assert "原任务报告要求：本任务必须提供共享报告" in repair_prompt
    # 恢复后的结果能直接通过 worker gate 的共享报告正文校验。
    task = {"attempt": 1, "acceptance": {"report": "写明结论、证据与限制"}}
    assert acceptance_report.from_runner(task, outcome.result, None) == {
        "attempt": 1,
        "body": REPORT_BODY,
        "source": "runner",
    }


def test_valid_shape_with_null_report_repairs_required_report_in_same_session():
    """实现已完成但 report 为空时，先在同一会话补写报告，不重跑原任务。"""
    bridge = FakeBridge(
        [
            {"phase": "finished", "text": COMPLETED, "failure": None},
            {"phase": "finished", "text": COMPLETED_WITH_REPORT, "failure": None},
        ]
    )
    runner = make_runner(bridge, model="m1")
    runner.timeout_seconds = 3600
    outcome = runner.run(Path("."), REPORT_REQUIRED_PROMPT, task_id="ho-1", attempt=1)

    assert outcome.status == "completed"
    assert outcome.result["report"] == REPORT_BODY
    assert len(bridge.starts) == 2
    assert bridge.resume_ids == [None, "session-1"]
    assert bridge.starts[1]["request_id"] == "handoff-ho-1-1-repair"
    repair_prompt = bridge.starts[1]["prompt"]
    assert "report: 本任务必须提供共享验收报告" in repair_prompt
    assert "不要重做任何工作" in repair_prompt
    assert "Implement feature" not in repair_prompt


def test_missing_json_repair_prompt_requires_report_when_task_demands_it():
    """最终消息没有 JSON 时，补发结果的修复提示词也不能示范 report:null。"""
    bridge = FakeBridge(
        [
            {"phase": "finished", "text": "已完成实现，报告见仓库文件。", "failure": None},
            {"phase": "finished", "text": COMPLETED_WITH_REPORT, "failure": None},
        ]
    )
    runner = make_runner(bridge, model="m1")
    runner.timeout_seconds = 3600
    outcome = runner.run(Path("."), REPORT_REQUIRED_PROMPT, task_id="ho-1", attempt=1)

    assert outcome.status == "completed"
    assert outcome.result["report"] == REPORT_BODY
    assert len(bridge.starts) == 2
    repair_prompt = bridge.starts[1]["prompt"]
    assert "不得写 null" in repair_prompt
    assert "没有报告时 report 写 null" not in repair_prompt
    assert "原任务报告要求：本任务必须提供共享报告" in repair_prompt
    assert "也不要把报告留在目标仓库" in repair_prompt


def test_missing_required_report_without_repair_budget_reaches_gate_diagnostic():
    """没有补救预算时仍把已完成结果交给 worker，由 gate 给出报告诊断。"""
    bridge = FakeBridge([{"phase": "finished", "text": COMPLETED, "failure": None}])
    runner = make_runner(bridge, model="m1")
    outcome = runner.run(Path("."), REPORT_REQUIRED_PROMPT, task_id="ho-1", attempt=1)

    assert outcome.status == "completed"
    assert outcome.result["report"] is None
    assert len(bridge.starts) == 1


def test_origin_change_prompt_forcing_null_report_does_not_repair_for_report():
    """原会话追加请求明确要求 report 填 null，不能因复用任务正文而强行补报告。"""
    origin_prompt = (
        "这是原交接任务 ho-1 中经后端批准的追加代码请求。报告填 null。最终按任务的 JSON Schema 输出。\n\n"
        + REPORT_REQUIRED_PROMPT
    )
    bridge = FakeBridge([{"phase": "finished", "text": COMPLETED, "failure": None}])
    runner = make_runner(bridge, model="m1")
    runner.timeout_seconds = 3600
    outcome = runner.run(Path("."), origin_prompt, task_id="ho-1", attempt=1)

    assert outcome.status == "completed"
    assert len(bridge.starts) == 1


@pytest.mark.parametrize("final_text", ["", "已经处理完毕。"])
def test_empty_or_prose_reply_repairs_in_the_same_session(final_text):
    bridge = FakeBridge([{"text": final_text}, {"text": COMPLETED}])
    runner = make_runner(bridge, fallbacks=[{"provider": "p2", "model": "m2"}])
    runner.timeout_seconds = 3600
    outcome = runner.run(Path("."), "Implement feature", task_id="ho-1", attempt=1)

    assert outcome.status == "completed"
    assert [call["model"] for call in bridge.starts] == ["m1", "m1"]
    assert bridge.resume_ids == [None, "session-1"]
    assert bridge.starts[1]["request_id"] == "handoff-ho-1-1-repair"
    assert "不要重做任何工作" in bridge.starts[1]["prompt"]
    assert "Implement feature" not in bridge.starts[1]["prompt"]


@pytest.mark.parametrize("repair_response", [
    {"text": ""},
    {"text": "", "failure": {"code": "RATE_LIMIT", "message": "too fast"}},
    {"text": "", "failure": {"code": "UNSUPPORTED_REASONING_EFFORT", "message": "not allowed"}},
])
def test_failed_result_repair_never_replays_implementation_or_uses_another_model(repair_response):
    bridge = FakeBridge([{"text": "already implemented"}, repair_response, {"text": COMPLETED}])
    runner = make_runner(bridge, effort="high", fallbacks=[{"provider": "p2", "model": "m2"}])
    runner.timeout_seconds = 3600
    outcome = runner.run(Path("."), "Implement feature", task_id="ho-1", attempt=1)

    assert outcome.status == "invalid_output"
    assert outcome.failure is None  # Do not auto-requeue the implementation over a repair error.
    assert "不重新执行原任务" in outcome.message
    assert [call["model"] for call in bridge.starts] == ["m1", "m1"]
    assert bridge.resume_ids == [None, "session-1"]
    assert len(bridge.script) == 1


def test_repair_after_fallback_does_not_surface_an_earlier_quota_failure_for_retry():
    bridge = FakeBridge([
        {"text": "", "failure": {"code": "QUOTA", "message": "no balance"}},
        {"text": "already implemented"},
        {"text": ""},
    ])
    runner = make_runner(bridge, fallbacks=[{"provider": "p2", "model": "m2"}])
    runner.timeout_seconds = 3600
    outcome = runner.run(Path("."), "Implement feature", task_id="ho-1", attempt=1)

    assert outcome.status == "invalid_output"
    assert outcome.failure is None
    assert [call["model"] for call in bridge.starts] == ["m1", "m2", "m2"]
    assert bridge.resume_ids == [None, "session-1", "session-1"]
    assert [call["request_id"].endswith("-repair") for call in bridge.starts] == [False, False, True]


@pytest.mark.parametrize("final_text", ["", SCHEMA_INVALID])
def test_cancelled_before_result_repair_does_not_dispatch(final_text):
    bridge = FakeBridge([{"text": final_text}, {"text": COMPLETED}])
    runner = make_runner(bridge, fallbacks=[{"provider": "p2", "model": "m2"}])
    runner.timeout_seconds = 3600
    cancel = threading.Event()

    def on_event(line):
        if "要求按契约重发结果" in line:
            cancel.set()

    runner.on_event = on_event
    outcome = runner.run(Path("."), "Implement feature", task_id="ho-1", attempt=1, cancel_event=cancel)
    assert outcome.status == "failed"
    assert "已取消" in outcome.message
    assert len(bridge.starts) == 1


# -- 流程问题先问前端再继续（ho-20261230-3GY4QE9V 教训） ----------------------


FLOW_ABORT = (
    "本轮在实现开始前的仓库探索阶段即被中断，未改动任何文件。"
    "中断原因属流程层面而非代码不可改或需求歧义，因此没有向前端提问，直接结束。"
)


def _runner_with_questions(bridge):
    runner = make_runner(bridge)
    runner.timeout_seconds = 3600
    runner.question_bridge = FakeQuestions([])
    runner.question_bridge.answers = {}
    return runner


def test_collaboration_prompt_requires_asking_before_aborting_on_flow_problems():
    bridge = FakeBridge([{"text": COMPLETED}])
    runner = _runner_with_questions(bridge)
    outcome = runner.run(Path("."), "Implement feature", task_id="ho-1", attempt=1)

    assert outcome.status == "completed"
    prompt = bridge.starts[0]["prompt"]
    assert "ask_user_question" in prompt
    assert "流程/步骤问题" in prompt
    assert "而不是直接中断报错" in prompt
    assert "这不是需求歧义" in prompt


def test_repair_prompts_require_asking_before_aborting_on_flow_problems():
    runner = _runner_with_questions(FakeBridge([]))
    for text in (runner._result_missing_prompt(), runner._result_repair_prompt(["缺少字段"])):
        assert "ask_user_question" in text
        assert "流程" in text
        assert "不得只写说明就结束" in text


def test_flow_interruption_gets_clarify_continuation_before_failing():
    """补发也因流程问题停住时，同一会话再续一次先问前端再继续，而不是直接报错。"""
    bridge = FakeBridge([
        {"text": FLOW_ABORT},
        {"text": FLOW_ABORT},
        {"text": COMPLETED},
    ])
    runner = _runner_with_questions(bridge)
    outcome = runner.run(Path("."), "Implement feature", task_id="ho-1", attempt=1)

    assert outcome.status == "completed"
    assert [call["request_id"] for call in bridge.starts] == [
        "handoff-ho-1-1", "handoff-ho-1-1-repair", "handoff-ho-1-1-clarify"
    ]
    assert bridge.resume_ids == [None, "session-1", "session-1"]
    clarify_prompt = bridge.starts[2]["prompt"]
    assert "ask_user_question" in clarify_prompt
    assert "原前端会话" in clarify_prompt
    assert "流程" in clarify_prompt


def test_clarify_continuation_is_bounded():
    bridge = FakeBridge([{"text": FLOW_ABORT}, {"text": FLOW_ABORT}, {"text": FLOW_ABORT}, {"text": COMPLETED}])
    runner = _runner_with_questions(bridge)
    outcome = runner.run(Path("."), "Implement feature", task_id="ho-1", attempt=1)

    assert outcome.status == "invalid_output"
    assert "提问确认后续聊未通过" in outcome.message
    assert len(bridge.starts) == 3, "澄清续聊最多一次，不得无限续聊"


def test_clarify_continuation_skipped_on_model_failure():
    bridge = FakeBridge([
        {"text": FLOW_ABORT},
        {"text": "", "failure": {"code": "QUOTA", "message": "no balance"}},
        {"text": COMPLETED},
    ])
    runner = _runner_with_questions(bridge)
    outcome = runner.run(Path("."), "Implement feature", task_id="ho-1", attempt=1)

    assert outcome.status == "invalid_output"
    assert outcome.failure is None
    assert len(bridge.starts) == 2
