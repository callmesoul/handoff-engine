"""_atomic_write 的 Windows 加固：os.replace 撞上瞬时占用要重试而不是判死。

背景：Windows 上目标文件被别的进程打开（CLI show/list、面板 peek、杀毒扫描
.tmp-*.json）时 os.replace 抛 PermissionError [WinError 5]。一次失败曾把整个
attempt 判成 internal 失败（ho-20261228-Z1J1277Z attempt 4）。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from handoff.errors import ConflictError
from handoff.store import TaskStore


def test_replace_retry_succeeds_after_transient_permission_error(monkeypatch, tmp_path: Path):
    dst = tmp_path / "t.json"
    dst.write_text("old", encoding="utf-8")
    src = tmp_path / "s.json"
    src.write_text("new", encoding="utf-8")

    calls = {"n": 0}
    real_replace = os.replace

    def flaky(src_, dst_, *a, **kw):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise PermissionError(5, "拒绝访问。")
        return real_replace(src_, dst_, *a, **kw)

    monkeypatch.setattr(os, "replace", flaky)
    monkeypatch.setattr("time.sleep", lambda s: None)

    TaskStore._replace_with_retry(str(src), dst, attempts=6, base_delay=0.001)

    assert calls["n"] == 3
    assert dst.read_text(encoding="utf-8") == "new"
    assert not src.exists()


def test_replace_retry_gives_up_and_raises(monkeypatch, tmp_path: Path):
    dst = tmp_path / "t.json"
    dst.write_text("old", encoding="utf-8")
    src = tmp_path / "s.json"
    src.write_text("new", encoding="utf-8")

    def always_denied(src_, dst_, *a, **kw):
        raise PermissionError(5, "拒绝访问。")

    monkeypatch.setattr(os, "replace", always_denied)
    slept = []
    monkeypatch.setattr("time.sleep", slept.append)
    store = object.__new__(TaskStore)
    with pytest.raises(PermissionError):
        store._replace_with_retry(str(src), dst, attempts=3, base_delay=0.001)
    assert slept == [0.001, 0.002]

def test_release_lease_is_idempotent_for_open_with_stale_claim(tmp_path):
    """open 状态下清残留租约不能被"状态没有变化"挡住（Z1J1277Z attempt 5 教训）。"""
    from handoff.store import TaskStore

    store = object.__new__(TaskStore)
    current = {"id": "t1", "status": "open", "revision": 7, "claim": None}
    store.get = lambda task_id, sync=True: dict(current)

    # 场景一：open 且无租约 → 幂等返回，绝不触发写
    def no_write(task_id, apply, **kw):
        raise AssertionError("无租约可释放时不应写盘")

    store._write = no_write
    out = store.release_lease("t1", actor="lead", reason="x", sync=False)
    assert out["status"] == "open"
    with pytest.raises(ConflictError, match="revision"):
        store.release_lease("t1", actor="lead", reason="x", expected_revision=6, sync=False)

    # 场景二：open 但挂着未过期残留租约 → 走写盘清 claim（open→open 合法）
    current["claim"] = {"worker_id": "handoff-panel",
                        "claimed_at": "2026-12-29T00:07:04Z",
                        "lease_expires_at": "2999-01-01T00:00:00Z",
                        "heartbeat_at": "2026-12-29T00:52:02Z"}
    written = {}

    def fake_write(task_id, apply, **kw):
        apply(current)
        written.update(current)
        return dict(current)

    store._write = fake_write
    out2 = store.release_lease("t1", actor="lead", reason="x", sync=False)
    assert out2["claim"] is None and out2["status"] == "open"
    assert written["claim"] is None
