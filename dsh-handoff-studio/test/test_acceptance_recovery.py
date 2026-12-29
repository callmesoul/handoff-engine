"""回归：验收锁随真实工作线程转交、释放和回收。"""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

ENGINE_SRC = Path(__file__).resolve().parents[1].parent / "src"
for extra in (str(ENGINE_SRC), str(Path(__file__).resolve().parents[1] / "engine")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from handoff import cli  # noqa: E402
from handoff.errors import ConflictError  # noqa: E402
from handoff.panel import service as panel_service  # noqa: E402
import handoff_studio.service as studio  # noqa: E402


def _bare_service(cls=panel_service.PanelService):
    """最小服务对象：只带验收锁与状态槽位，不起引擎、不碰仓库。"""
    svc = object.__new__(cls)
    svc._lock = threading.RLock()
    svc._verify_mutex = threading.Lock()
    svc._verify_owner = None
    svc._verify_changed = threading.Condition(svc._lock)
    svc._advance = None
    svc._deliver = None
    svc._advance_thread = None
    svc._deliver_thread = None
    svc._require_backend = lambda _action: None
    svc._store = lambda **_kw: SimpleNamespace(peek=lambda task_id: {"id": task_id, "status": "deployed"})
    svc.config = object()
    return svc


def test_stale_advance_record_is_not_active():
    svc = _bare_service()
    svc._advance = {"task_id": "old", "done": False, "started_at": "old"}
    assert svc._advance_is_active() is False


def test_live_advance_thread_marks_record_active():
    svc = _bare_service()
    unrelated = _bare_service()
    svc._advance = {"task_id": "live", "done": False}
    started = threading.Event()
    release = threading.Event()

    def body():
        started.set()
        release.wait(5)

    thread = threading.Thread(target=body, name="panel-advance-live", daemon=True)
    svc._advance_thread = thread
    thread.start()
    try:
        assert started.wait(5)
        assert svc._advance_is_active() is True
        assert unrelated._advance_is_active() is False
    finally:
        release.set()
        thread.join(timeout=5)


def test_stale_deliver_record_is_not_active():
    svc = _bare_service()
    svc._deliver = {"task_id": "old", "done": False}
    assert svc._deliver_is_active() is False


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
        assert svc._acquire_verify_mutex()
        started.set()
        release.wait(5)
        svc._release_verify_mutex()

    holder = threading.Thread(target=body, name="panel-deliver-live", daemon=True)
    holder.start()
    try:
        assert started.wait(5)
        svc._release_verify_mutex()  # a non-owner cannot release another thread's lock
        assert svc._verify_owner is holder
        assert svc._acquire_verify_mutex() is False
    finally:
        release.set()
        holder.join(timeout=5)


def test_force_to_deliverable_tolerates_stale_deliver_record():
    """studio 强制验收：上一次失败的 deliver 槽位不能挡住本次强制进入验收。"""
    fake = _bare_service(studio.StudioService)
    fake._deliver = {"task_id": "old", "done": False}
    # _FORCE_ACCEPTABLE 是类常量，failed 在内；本任务无交付物 → 不动状态。
    store = type(
        "Store",
        (),
        {"peek": lambda self, tid: {"id": tid, "status": "failed", "revision": 1, "result": {}}},
    )()
    fake._store = lambda *, push=True: store
    # 不应抛「已有验收在进行」
    fake._force_to_deliverable("ho-failed")


@pytest.mark.parametrize("entry", ["deliver", "advance", "reverify_task"])
def test_spawn_failure_rolls_back_lock_and_slot(monkeypatch, entry):
    svc = _bare_service()
    monkeypatch.setattr(
        threading.Thread, "start", lambda self: (_ for _ in ()).throw(RuntimeError("cannot spawn"))
    )
    with pytest.raises(RuntimeError, match="cannot spawn"):
        getattr(svc, entry)("ho-fail")
    slot = svc._deliver if entry == "deliver" else svc._advance
    assert slot["done"] is True
    assert "启动失败" in slot["error"]
    assert not svc._verify_mutex.locked()
    assert svc._verify_owner is None


@pytest.mark.parametrize("entry, worker", [
    ("deliver", "_deliver_task"),
    ("advance", "_advance_task"),
    ("reverify_task", "_reverify_task"),
])
def test_owner_stays_with_worker_after_request_thread_exits(monkeypatch, entry, worker):
    svc = _bare_service()
    entered = threading.Event()
    finish = threading.Event()
    owners = []

    def background(*args):
        owners.append((threading.current_thread(), svc._verify_owner))
        entered.set()
        finish.wait(5)

    monkeypatch.setattr(svc, worker, background)
    request = threading.Thread(target=getattr(svc, entry), args=("ho-first",))
    request.start()
    try:
        request.join(timeout=5)
        assert not request.is_alive()
        assert entered.wait(5)
        actual_thread, lock_owner = owners[0]
        assert lock_owner is actual_thread and actual_thread is not request
        svc._release_verify_mutex()
        assert not svc._acquire_verify_mutex()
        competing = svc.advance if entry == "deliver" else svc.deliver
        with pytest.raises(ConflictError, match="已有部署/验收在进行"):
            competing("ho-second")
    finally:
        finish.set()
        if owners:
            owners[0][0].join(timeout=5)
    assert svc._acquire_verify_mutex()
    svc._release_verify_mutex()


def test_auto_deliver_waits_for_worker_then_acquires_as_itself(monkeypatch):
    svc = _bare_service()
    manual_started = threading.Event()
    manual_finish = threading.Event()
    followup_waiting = threading.Event()
    calls = []

    def fake_deliver(args, _config):
        calls.append((args.task_id, svc._verify_owner, threading.current_thread()))
        if args.task_id == "ho-manual":
            manual_started.set()
            manual_finish.wait(5)
        return {"result": "verified"}

    acquire = svc._acquire_verify_mutex

    def tracked_acquire(*, timeout=0):
        if timeout:
            followup_waiting.set()
        return acquire(timeout=timeout)

    monkeypatch.setattr(cli, "cmd_deliver", fake_deliver)
    monkeypatch.setattr(svc, "_acquire_verify_mutex", tracked_acquire)
    svc._VERIFY_WAIT_SECONDS = 5
    svc._store = lambda **_kw: SimpleNamespace(get=lambda task_id: {
        "id": task_id, "status": "deployed", "deployment": {"target_sha": "a" * 40},
    })
    run = SimpleNamespace(
        task_id="ho-auto", error=None, cancel_event=threading.Event(), wait_deployment=True, logs=[],
    )
    request = threading.Thread(target=svc.deliver, args=("ho-manual",))
    request.start()
    followup = threading.Thread(target=svc._auto_deliver, args=(run,))
    try:
        request.join(timeout=5)
        assert manual_started.wait(5)
        followup.start()
        assert followup_waiting.wait(5)
        assert [task_id for task_id, *_ in calls] == ["ho-manual"]
    finally:
        manual_finish.set()
        if followup.ident is not None:
            followup.join(timeout=5)
    assert [task_id for task_id, *_ in calls] == ["ho-manual", "ho-auto"]
    assert all(owner is thread for _, owner, thread in calls)
    assert not svc._verify_mutex.locked()


def test_studio_force_does_not_write_status_before_lock_is_acquired():
    svc = _bare_service(studio.StudioService)
    task = {"id": "ho-forced", "status": "verified", "revision": 1, "result": {"merge_sha": "a" * 40}}
    updates = []

    def update(_task_id, *, mutate, **_kw):
        mutate(task)
        updates.append(task.copy())
        return task

    svc._store = lambda **_kw: SimpleNamespace(peek=lambda _task_id: task.copy(), update=update)
    assert svc._acquire_verify_mutex()  # represents auto acceptance / advance / reverify
    try:
        with pytest.raises(ConflictError, match="已有部署/验收在进行"):
            svc.deliver(task["id"], force=True)
        assert task["status"] == "verified"
        assert updates == []
    finally:
        svc._release_verify_mutex()
