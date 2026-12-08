"""回归：失败的恢复推进/验收不能把后续验收入口永久锁死。

现场：面板报「已有部署/验收在进行（含恢复推进），请等它结束」，但任务已经 failed、
没有验收线程在跑。根因有两条：

1. ``_advance`` / ``_deliver`` 是单个复用槽位：入口先写 ``done=False``，但如果抢锁
   失败或线程 spawn 失败，没人把它改回 ``done=True``。于是那条旧记录永远挡住后续
   所有 advance / reverify / deliver。
2. ``_verify_mutex`` 是普通 Lock，持有它的线程异常退出后锁再也不会释放，面板从此
   一直以为「有验收在进行」，同样要重启插件才能恢复。

修复用「持有者线程是否还活着」作为权威判断，陈旧记录和泄漏锁都能原地收回。
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

ENGINE_SRC = Path(__file__).resolve().parents[1].parent / "src"
for extra in (str(ENGINE_SRC), str(Path(__file__).resolve().parents[1] / "engine")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from handoff.errors import ConflictError  # noqa: E402
from handoff.panel import service as panel_service  # noqa: E402
import handoff_studio.service as studio  # noqa: E402


def _bare_service():
    """最小服务对象：只带验收锁与状态槽位，不起引擎、不碰仓库。"""
    svc = object.__new__(panel_service.PanelService)
    svc._lock = threading.RLock()
    svc._verify_mutex = threading.Lock()
    svc._verify_owner = None
    svc._advance = None
    svc._deliver = None
    return svc


def test_stale_advance_record_is_not_active():
    svc = _bare_service()
    svc._advance = {"task_id": "old", "done": False, "started_at": "old"}
    # 没有活着的 panel-advance-* / panel-reverify-* 线程 → 陈旧记录
    assert svc._advance_is_active(svc._advance) is False
    # done=True 的记录也永远不算活跃
    assert svc._advance_is_active({"task_id": "old", "done": True}) is False
    assert svc._advance_is_active(None) is False


def test_live_advance_thread_marks_record_active():
    svc = _bare_service()
    svc._advance = {"task_id": "live", "done": False}
    started = threading.Event()
    release = threading.Event()

    def body():
        started.set()
        release.wait(5)

    thread = threading.Thread(target=body, name="panel-advance-live", daemon=True)
    thread.start()
    try:
        assert started.wait(5)
        assert svc._advance_is_active(svc._advance) is True
    finally:
        release.set()
        thread.join(timeout=5)


def test_stale_deliver_record_is_not_active():
    svc = _bare_service()
    svc._deliver = {"task_id": "old", "done": False}
    assert svc._deliver_is_active(svc._deliver) is False
    assert svc._deliver_is_active({"task_id": "old", "done": True}) is False
    assert svc._deliver_is_active(None) is False


def test_leaked_verify_mutex_from_dead_thread_is_recovered():
    """核心回归：持有验收锁的线程已经死了，下一次验收必须能拿到锁。"""
    svc = _bare_service()

    dead = threading.Thread(target=lambda: None, daemon=True)
    dead.start()
    dead.join(timeout=5)

    # 模拟那个线程生前拿到了验收锁、但退出时没释放（锁泄漏）。
    assert svc._verify_mutex.acquire(blocking=False)
    svc._verify_owner = dead

    with svc._lock:
        assert svc._acquire_verify_mutex() is True
        assert svc._verify_owner is threading.current_thread()
    svc._release_verify_mutex()
    assert not svc._verify_mutex.locked()
    assert svc._verify_owner is None


def test_live_verify_mutex_owner_still_blocks():
    """真在验收时不能被误收回：活着的持有者仍然挡住并发入口。"""
    svc = _bare_service()
    started = threading.Event()
    release = threading.Event()

    def body():
        svc._verify_mutex.acquire()
        svc._verify_owner = threading.current_thread()
        started.set()
        release.wait(5)
        svc._verify_mutex.release()

    holder = threading.Thread(target=body, name="panel-deliver-live", daemon=True)
    holder.start()
    try:
        assert started.wait(5)
        with svc._lock:
            assert svc._acquire_verify_mutex() is False
    finally:
        release.set()
        holder.join(timeout=5)


def test_force_to_deliverable_tolerates_stale_deliver_record():
    """studio 强制验收：上一次失败的 deliver 槽位不能挡住本次强制进入验收。"""
    fake = object.__new__(studio.StudioService)
    fake._lock = threading.RLock()
    fake._deliver = {"task_id": "old", "done": False}
    fake._verify_mutex = threading.Lock()
    fake._verify_owner = None
    # _FORCE_ACCEPTABLE 是类常量，failed 在内；本任务无交付物 → 不动状态。
    store = type(
        "Store",
        (),
        {"peek": lambda self, tid: {"id": tid, "status": "failed", "revision": 1, "result": {}}},
    )()
    fake._store = lambda *, push=True: store
    # 不应抛「已有验收在进行」
    fake._force_to_deliverable("ho-failed")


def test_deliver_spawn_failure_rolls_back_lock_and_slot(monkeypatch):
    """后台线程 spawn 失败时不能留下「有验收在进行」的僵尸状态。"""
    svc = _bare_service()
    monkeypatch.setattr(
        threading.Thread, "start", lambda self: (_ for _ in ()).throw(RuntimeError("cannot spawn"))
    )
    with pytest.raises(RuntimeError, match="cannot spawn"):
        panel_service.PanelService.deliver(svc, "ho-fail")
    assert svc._deliver["done"] is True
    assert "启动失败" in svc._deliver["error"]
    assert not svc._verify_mutex.locked()
    assert svc._verify_owner is None
