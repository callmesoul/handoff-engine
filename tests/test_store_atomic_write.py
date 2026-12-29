"""_atomic_write 的 Windows 加固：os.replace 撞上瞬时占用要重试而不是判死。

背景：Windows 上目标文件被别的进程打开（CLI show/list、面板 peek、杀毒扫描
.tmp-*.json）时 os.replace 抛 PermissionError [WinError 5]。一次失败曾把整个
attempt 判成 internal 失败（ho-20261228-Z1J1277Z attempt 4）。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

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
    monkeypatch.setattr("time.sleep", lambda s: None)
    store = object.__new__(TaskStore)
    with pytest.raises(PermissionError):
        store._replace_with_retry(str(src), dst, attempts=3, base_delay=0.001)
