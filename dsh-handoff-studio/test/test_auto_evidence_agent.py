# -*- coding: utf-8 -*-
"""自动补证据执行器（场景型 evidence_scenarios）的单元/服务层测试。

背景：`decide()` 对声明了 evidence_scenarios 的任务必须返回 idle（通用只读探测
不能代替场景实测）。服务层在此之上增加一条自动通道：派一个 DSH Agent 去做
真实 dev 实测、写报告、submit-evidence、deliver。本文件钉住：
  1. 只有 deployed + awaiting_business_evidence + evidence_scenarios 才派；
  2. 运行时去重（同一任务同一 attempt 不重复派）；
  3. 每个 attempt 最多 EVIDENCE_AGENT_MAX_RUNS 次；
  4. 提示词自带场景 ID、observed_sha、attempt 与 handoff-evidence 围栏格式；
  5. 未声明的普通任务不会被误派。
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

ENGINE_DIR = Path(__file__).resolve().parents[1] / "engine"
ENGINE_SRC = Path(__file__).resolve().parents[1].parent / "src"
for extra in (str(ENGINE_SRC), str(ENGINE_DIR)):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import handoff_studio.service as studio  # noqa: E402
from handoff_studio import auto_evidence as ae  # noqa: E402


def _task(**over):
    task = {
        "id": "ho-agent-1",
        "title": "跨端核销与参考码",
        "status": "deployed",
        "attempt": 1,
        "require_business_evidence": True,
        "requirement": "POST /saas/host/event/check-in {...}；六位 reference 100000-999999。",
        "target": {"repo": "acme/api", "base_ref": "develop"},
        "deployment": {"url": "https://api.dev.example", "observed_sha": "a" * 40},
        "acceptance": {
            "report": "逐场景实测；按 handoff-evidence 报 observed_sha 与布尔值。",
            "checks": [],
            "evidence_scenarios": {
                "scenario-one": {"expected": True},
                "scenario-two": {"expected": True},
            },
        },
        "result": {"verification_outcome": ae.AWAITING},
    }
    task.update(over)
    return task


class _Store:
    def __init__(self, tasks):
        self.tasks = {t["id"]: t for t in tasks}

    def peek(self, task_id):
        return dict(self.tasks.get(task_id) or {})

    def peek_tasks(self, *, status=None):
        wanted = {status} if isinstance(status, str) else set(status or ())
        return [dict(t) for t in self.tasks.values() if not wanted or t.get("status") in wanted]

    def events(self, task_id):
        return []


class _Outcome:
    def __init__(self, ok=True, message=""):
        self.ok = ok
        self.status = "completed" if ok else "failed"
        self.message = message


class _FakeRunner:
    def __init__(self, hold=None, outcome=None):
        self.calls = []
        self.hold = hold
        self.outcome = outcome or _Outcome(True)
        self.done = threading.Event()

    def run(self, workdir, prompt, *, task_id, attempt, cancel_event=None):
        self.calls.append({
            "workdir": str(workdir), "prompt": prompt, "task_id": task_id, "attempt": attempt,
        })
        if self.hold is not None:
            self.hold.wait(timeout=5)
        self.done.set()
        return self.outcome


def _svc(tasks, runner, auto_evidence=True, root=None):
    class FakeService(studio.StudioService):
        def __init__(self):
            self.root = Path(root or (Path(__file__).resolve().parent / "_tmp_evidence_root"))
            self._store_obj = _Store(tasks)
            self.runner = runner
            self.submitted = []
            self.delivered = []
            self._auto_evidence_cooldown = {}
            self._auto_evidence_history = []
            self._auto_evidence_stop = threading.Event()
            self._auto_evidence_thread = None
            self._panel_state = {
                "mode": "manual",
                "auto": {"auto_evidence": auto_evidence, "auto_accept": False},
                "studio": {},
            }
            self._lock = threading.RLock()

        def _store(self, *, push=True):
            return self._store_obj

        def _build_runner(self, executor, **kwargs):
            assert executor == "dsh"
            return self.runner

    return FakeService()


# -- 纯函数 -----------------------------------------------------------------

def test_scenario_evidence_needed_only_for_scenario_awaiting_tasks():
    assert ae.scenario_evidence_needed(_task()) is True
    assert ae.scenario_evidence_needed(_task(status="verified")) is False
    assert ae.scenario_evidence_needed(_task(require_business_evidence=False)) is False
    t = _task()
    t["result"] = {}
    assert ae.scenario_evidence_needed(t) is False
    t = _task()
    t["acceptance"] = {"evidence_scenarios": {}}
    assert ae.scenario_evidence_needed(t) is False
    t = _task()
    t["acceptance"] = {}
    assert ae.scenario_evidence_needed(t) is False


def test_agent_prompt_contains_scenarios_sha_and_fence_instructions():
    prompt = ae.build_agent_prompt(
        _task(), root=r"D:\handoff\store-github", workdir=r"D:\handoff\store-github\.handoff-run\evidence-runs\x",
        handoffctl="handoffctl.exe",
    )
    assert "ho-agent-1" in prompt
    assert "scenario-one" in prompt and "scenario-two" in prompt
    assert "a" * 40 in prompt
    assert "handoff-evidence" in prompt
    assert "submit-evidence" in prompt and "deliver" in prompt
    assert "attempt 1" in prompt or "--attempt 1" in prompt
    assert "D:\\handoff\\store-github" in prompt
    assert "不许编造" in prompt


# -- 服务层：派单 / 去重 / 上限 ------------------------------------------------

def test_sweep_dispatches_evidence_agent_for_scenario_task(tmp_path):
    runner = _FakeRunner()
    svc = _svc([_task()], runner, root=tmp_path)
    fired = svc.auto_evidence_sweep()
    assert [f["action"] for f in fired] == ["evidence_agent"]
    assert runner.done.wait(5)
    # 等待后台线程收尾
    for _ in range(50):
        if runner.calls and svc._evidence_agent_runs["ho-agent-1"]["status"] != "running":
            break
        time.sleep(0.05)
    assert len(runner.calls) == 1
    call = runner.calls[0]
    assert "scenario-one" in call["prompt"]
    assert call["task_id"].endswith("#evidence")   # 不覆盖任务原会话索引
    assert call["attempt"] == 1
    rec = svc._evidence_agent_runs["ho-agent-1"]
    assert rec["status"] == "completed"
    assert (tmp_path / ".handoff-run" / "evidence-runs" / "ho-agent-1" / "attempt-1" / "prompt.md").is_file()


def test_running_agent_is_not_dispatched_twice(tmp_path):
    hold = threading.Event()
    runner = _FakeRunner(hold=hold)
    svc = _svc([_task()], runner, root=tmp_path)
    assert len(svc.auto_evidence_sweep()) == 1
    time.sleep(0.2)
    svc._auto_evidence_cooldown.clear()          # 模拟冷却已过
    fired2 = svc.auto_evidence_sweep()
    assert fired2 == []
    assert svc._auto_evidence_history[-1]["action"] == "idle"
    assert "运行中" in svc._auto_evidence_history[-1]["reason"]
    assert len(runner.calls) == 1
    hold.set()
    assert runner.done.wait(5)


def test_agent_runs_are_capped_per_attempt(tmp_path):
    runner = _FakeRunner(outcome=_Outcome(False, "模拟失败"))
    svc = _svc([_task()], runner, root=tmp_path)
    for _ in range(3):
        svc.auto_evidence_sweep()
        time.sleep(0.3)
        svc._auto_evidence_cooldown.clear()
    assert len(runner.calls) == svc.EVIDENCE_AGENT_MAX_RUNS == 2
    assert svc._auto_evidence_history[-1]["action"] == "idle"
    assert "已运行 2 次" in svc._auto_evidence_history[-1]["reason"]


def test_non_scenario_task_does_not_dispatch_agent(tmp_path):
    t = _task()
    t["acceptance"] = {"report": "", "checks": []}     # 无 evidence_scenarios
    runner = _FakeRunner()
    svc = _svc([t], runner, root=tmp_path)
    svc.auto_evidence_sweep()
    time.sleep(0.2)
    assert runner.calls == []
    assert getattr(svc, "_evidence_agent_runs", {}) == {}


def test_disabled_switch_never_dispatches(tmp_path):
    runner = _FakeRunner()
    svc = _svc([_task()], runner, auto_evidence=False, root=tmp_path)
    svc.auto_evidence_sweep()
    time.sleep(0.2)
    assert runner.calls == []
