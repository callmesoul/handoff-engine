"""并行执行的安全前提：同一 cache 上的 git 写操作必须串行 + 可重试。

面板并行跑任务时，每个 attempt 都是同一个 repo cache 上的一个 worktree。
`worktree add` / `fetch` 都写 `$GIT_DIR` 下的元数据，撞在一起会 `index.lock`
或写坏 `worktrees/`。这里钉住两件事：锁按 cache 路径区分且可重入，以及只有
真正的瞬时锁冲突才重试（其它失败必须立刻把错误交出去，绝不静默放过）。
"""

from __future__ import annotations

import threading

from handoff.workspace import _cache_lock, _looks_like_lock_conflict


class Result:
    def __init__(self, ok: bool, stderr: str = "", stdout: str = ""):
        self.ok = ok
        self.stderr = stderr
        self.stdout = stdout


def test_the_same_cache_gets_the_same_lock(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    assert _cache_lock(cache) is _cache_lock(cache)


def test_different_caches_get_different_locks(tmp_path):
    one = tmp_path / "one"
    two = tmp_path / "two"
    one.mkdir()
    two.mkdir()
    assert _cache_lock(one) is not _cache_lock(two)


def test_the_lock_is_reentrant(tmp_path):
    """prepare() 持锁时会调 remove()，同一个线程必须能再拿一次。"""
    cache = tmp_path / "cache"
    cache.mkdir()
    lock = _cache_lock(cache)
    with lock:
        assert lock.acquire(timeout=1), "the same thread must be able to re-enter"
        lock.release()


def test_the_lock_actually_serializes_threads(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    order: list[str] = []
    started = threading.Event()

    def hold():
        with _cache_lock(cache):
            started.set()
            order.append("first-in")
            threading.Event().wait(0.05)
            order.append("first-out")

    def wait_then_enter():
        started.wait(1)
        with _cache_lock(cache):
            order.append("second-in")

    first = threading.Thread(target=hold)
    second = threading.Thread(target=wait_then_enter)
    first.start()
    second.start()
    first.join(2)
    second.join(2)
    # 第二个人只能在第一个退出之后才进得去
    assert order == ["first-in", "first-out", "second-in"]


def test_index_lock_is_a_retryable_conflict():
    """并行时最常见的就是这种瞬时冲突：重试就能过。"""
    result = Result(ok=False, stderr="fatal: Unable to create '/x/index.lock': File exists.")
    assert _looks_like_lock_conflict(result) is True


def test_cannot_lock_ref_is_a_retryable_conflict():
    result = Result(ok=False, stderr="error: cannot lock ref 'refs/heads/codex/x': is at ...")
    assert _looks_like_lock_conflict(result) is True


def test_a_real_failure_is_not_retried():
    """「认证失败」「远端不存在」重试多少次都不会好，必须原样报出去。"""
    result = Result(ok=False, stderr="fatal: Authentication failed for 'https://example/api.git'")
    assert _looks_like_lock_conflict(result) is False
    missing = Result(ok=False, stderr="fatal: couldn't find remote ref refs/heads/nope")
    assert _looks_like_lock_conflict(missing) is False
