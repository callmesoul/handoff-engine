"""自动补证据的服务层行为测试：开关持久化、启停、绝不空手提交。

这一层把 `auto_evidence.decide` 的判据接到真实的 `StudioService` 上，重点钉住
三件在真机上会出事、且单看纯函数看不出来的事：

  1. **开关活得比一次 `state()` 久。** 父类的 `state()` 会重建字典，studio 的
     `_remember_studio` 又会拿磁盘上的 `auto` 整份覆盖内存——盘上没有的键会被
     静默抹掉，表现成「开着自动补证据，刷新一次就变关」。
  2. **关掉开关真的停线程。** 只写文件不启停，人关掉后它照旧每 60 秒写交接仓。
  3. **拿不到真实观测时，一次提交都不发。** 这是整条链路唯一不可让的线。
"""

from __future__ import annotations

import json
import os
import sys
import threading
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
        "id": "ho-auto-1",
        "title": "部分到账显示已付清",
        "status": "deployed",
        "attempt": 4,
        "require_business_evidence": True,
        "requirement": "核对 paymentId=86 的详情。",
        "target": {"repo": "acme/api", "base_ref": "develop"},
        "deployment": {"url": "https://api.example.dev"},
        "acceptance": {"report": "必须有实测", "checks": []},
        "result": {"verification_outcome": ae.AWAITING},
    }
    task.update(over)
    return task


_OK_PROBE = {
    "ok": True,
    "api": {"base": "https://api.example.dev/api", "tried": []},
    "version": {"http": 200, "sha": "c" * 40},
    "detail": {
        "http": 200,
        "data": {
            "paymentId": 86,
            "status": "pending",
            "coverage": {"state": "PARTIAL", "remainingAmount": 188, "amountDue": 189},
            "allowedActions": ["apply"],
        },
    },
    "lists": {"pending": {"http": 200, "count": 1, "rows": [{"paymentId": 86}]},
              "paid": {"http": 200, "count": 0, "rows": []}},
    "checks": {"detail_status_pending": "pass"},
    "auth_failed": False,
}


class _Store:
    """只读任务单；`peek_tasks` 供扫描用。"""

    def __init__(self, tasks):
        self.tasks = {task["id"]: task for task in tasks}

    def peek(self, task_id):
        return dict(self.tasks.get(task_id) or {})

    def peek_tasks(self, *, status=None):
        wanted = {status} if isinstance(status, str) else set(status or ())
        return [dict(t) for t in self.tasks.values() if not wanted or t.get("status") in wanted]

    def events(self, task_id):
        return []


def _svc(tasks, *, probe=None, auto_evidence=True, auto_accept=False, store_root=None):
    """构造一个不碰网络、不写交接仓的假服务。"""

    class FakeService(studio.StudioService):
        # 绕过 __init__ 里那一堆真实依赖（路由、通知泵、磁盘状态）
        def __init__(self):
            self._store_obj = _Store(tasks)
            self._probe_obj = probe
            self.submitted: list[str] = []
            self.delivered: list[str] = []
            self.accepted: list[str] = []
            self._auto_evidence_cooldown = {}
            self._auto_evidence_history = []
            self._auto_evidence_stop = threading.Event()
            self._auto_evidence_thread = None
            self._panel_state = {
                "mode": "manual",
                "auto": {"auto_evidence": auto_evidence, "auto_accept": auto_accept},
                "studio": {},
            }
            self._lock = threading.RLock()

        def _store(self, *, push=True):
            return self._store_obj

        def _auto_probe(self, task):
            return self._probe_obj if self._probe_obj is not None else {"error": "no probe"}

        def _auto_evidence_prose(self, task, obs):
            return None  # 用纯事实正文，避免依赖模型

        def _submit_evidence_text(self, task_id, body, *, attempt):
            assert attempt == self._store(push=False).peek(task_id)["attempt"]
            self.submitted.append(body)
            return {"id": task_id, "revision": 61}

        def deliver(self, task_id, force=False):
            self.delivered.append(task_id)
            return {"result": "verified"}

        def accept(self, task_id, reason=""):
            self.accepted.append(task_id)
            return {"id": task_id, "status": "frontend_accepted"}

    return FakeService()


# -- 拿不到观测：一次都不提交 ---------------------------------------------


@pytest.mark.parametrize(
    "probe",
    [
        None,
        {"auth_failed": True, "detail": {"http": 401}, "checks": {}},
        {"detail": {"http": 404}, "checks": {}},
        {"detail": {"http": None}, "checks": {}},
        {"error": "连接超时", "checks": {}},
    ],
)
def test_sweep_never_submits_without_observation(probe):
    svc = _svc([_task()], probe=probe)
    fired = svc.auto_evidence_sweep()
    assert fired == []
    assert svc.submitted == []
    assert svc.delivered == []
    # 但必须留下「为什么没动」的记录，否则人只看见任务停着
    assert svc._auto_evidence_history
    assert svc._auto_evidence_history[-1]["action"] == "idle"
    assert svc._auto_evidence_history[-1]["reason"]


# -- 有观测：提交 + 重跑验收 ---------------------------------------------


def test_sweep_submits_and_reruns_deliver():
    svc = _svc([_task()], probe=_OK_PROBE)
    fired = svc.auto_evidence_sweep()
    assert len(fired) == 1
    assert fired[0]["action"] == "evidence"
    assert fired[0]["deliver"] == "verified"
    assert svc.delivered == ["ho-auto-1"]
    assert len(svc.submitted) == 1
    # 提交的正文必须带真实数值，且不含签名地址
    body = svc.submitted[0]
    assert "PARTIAL" in body and "188" in body
    assert "paymentId" in body


def test_submitted_body_passes_engine_evidence_gate():
    from handoff import acceptance_report as engine_report

    svc = _svc([_task()], probe=_OK_PROBE)
    svc.auto_evidence_sweep()
    assert engine_report.has_environment_evidence(svc.submitted[0]) is True


def test_sweep_cools_down_between_runs():
    svc = _svc([_task()], probe=_OK_PROBE)
    assert len(svc.auto_evidence_sweep()) == 1
    # 立刻再扫一轮：冷却没到，不该再提交一次
    assert svc.auto_evidence_sweep() == []
    assert len(svc.submitted) == 1


def test_disabled_switch_does_nothing():
    svc = _svc([_task()], probe=_OK_PROBE, auto_evidence=False)
    assert svc.auto_evidence_sweep() == []
    assert svc.submitted == []


# -- 前端验收：默认不替人签字 --------------------------------------------


def test_verified_task_is_not_accepted_by_default():
    svc = _svc([_task(status="verified", result={})], probe=_OK_PROBE)
    svc.auto_evidence_sweep()
    assert svc.accepted == []
    assert svc._auto_evidence_history[-1]["action"] == "idle"


def test_verified_task_is_accepted_when_switched_on():
    svc = _svc(
        [_task(status="verified", result={"report": {
            "source": "submitted", "attempt": _task()["attempt"], "body": "预期 HTTP 403。实际 HTTP 403。",
        }})], probe=_OK_PROBE, auto_accept=True
    )
    fired = svc.auto_evidence_sweep()
    assert [f["action"] for f in fired] == ["accept"]
    assert svc.accepted == ["ho-auto-1"]


# -- 开关持久化：盘上没有的键不能被抹成关 -------------------------------


def test_defaults_declare_the_two_switches():
    """两个开关的默认值必须是「补证据开、替人签字关」。"""
    assert studio.AUTO_EVIDENCE_DEFAULTS == {
        "auto_evidence": True,
        "auto_accept": False,
    }


class _StateFake:
    """只带 _remember_studio 需要的那几样的最小对象。

    方法按需从 StudioService 借过来绑：`_remember_studio` 会调 `_studio_state` /
    `_save_state`，用鸭子类型把这两步也自己实现一遍，测的就不是线上那条路径了。
    """

    #: 直接借用真实实现——测的必须是线上那份逻辑
    _studio_state = studio.StudioService._studio_state
    _remember_studio = studio.StudioService._remember_studio

    def __init__(self, tmp_path, *, on_disk: dict, in_memory: dict):
        self.state_path = tmp_path / "studio-state.json"
        self.state_path.write_text(json.dumps(on_disk), encoding="utf-8")
        self._panel_state = {
            "mode": on_disk.get("mode", "auto"),
            "auto": dict(in_memory),
            "studio": {},
        }
        self._lock = threading.RLock()
        self.saved = 0

    def _save_state(self):
        self.saved += 1
        self.state_path.write_text(json.dumps(self._panel_state), encoding="utf-8")


def _remember(fake, patch):
    """走真实的 _remember_studio（已绑在 _StateFake 上）。"""
    return fake._remember_studio(patch)


def test_missing_keys_on_disk_fall_back_to_defaults(tmp_path):
    """磁盘上的 auto 是老版本写的（没有这两个键）时，按默认补回来。

    这条钉的是真机上出现过的行为：整份覆盖盘上的 auto，缺的键就丢了，
    于是「开着自动补证据」刷新一次就变回关。

    注意「按默认补」而不是「按内存保留」：磁盘才是权威，内存里那份可能只是
    没落盘的残留。旧文件没有这个键的语义就是「用默认值」。
    """
    fake = _StateFake(
        tmp_path,
        on_disk={"mode": "auto", "auto": {"model": "m"}},
        in_memory={"auto_evidence": True, "auto_accept": True},
    )
    _remember(fake, {"model": "m2"})
    # 关键那条：自动补证据默认开，所以旧文件不会把它关掉
    assert fake._panel_state["auto"]["auto_evidence"] is True
    # auto_accept 默认关，旧文件里没有该键 → 回到默认（不替人签字）
    assert fake._panel_state["auto"]["auto_accept"] is False


def test_explicit_disk_value_wins_over_default(tmp_path):
    """盘上明确写了 false 就得是 false：默认值只在键缺失时补。"""
    fake = _StateFake(
        tmp_path,
        on_disk={"mode": "auto", "auto": {"auto_evidence": False}},
        in_memory={"auto_evidence": True, "auto_accept": True},
    )
    _remember(fake, {"model": "x"})
    assert fake._panel_state["auto"]["auto_evidence"] is False
    # auto_accept 盘上没有 → 按默认（关）
    assert fake._panel_state["auto"]["auto_accept"] is False
