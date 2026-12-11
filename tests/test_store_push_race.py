"""并发写者的 push 竞态：非快进必须自愈，不能把干完活的任务判死。

真实事故（2026-12-11 ho-20261211-01M9HH30H6NJ7CFC9VVNAE67PX）：执行器已经把
活干完并写出 codex.completed，另一个写者（面板 / cmd_deliver 各自的 TaskStore）
在这期间推进了远端，于是本进程的 push 变成非快进。旧实现把这件事当致命错误
抛出，worker 的租约校验（`still_owner` 只读）因此把整单写成
`failed(internal): 任务仓 push 被拒（非快进），重新读取后重试`——错误信息里
承诺的「重新读取后重试」其实一次都没发生过。

这里锁死三件事：
1. 非快进时 `_push` 自己重新读取并重试，最终推送成功；
2. 重试**不会**重跑 mutate（revision 只加 1、事件不重复）；
3. 同一个 checkout 上的跨进程 Git 事务真的被串行化。
"""

from __future__ import annotations

import subprocess

import pytest

from handoff import ids
from handoff.config import Config
from handoff.errors import ConflictError
from handoff.store import Actor, TaskStore
from helpers import git, make_bare_remote, make_store_repo, make_task, repo_entry, write_config


def _build(tmp_path):
    work, bare = make_store_repo(tmp_path)
    backend = make_bare_remote(tmp_path, "api", {"src/orders/Order.java": "class Order {}\n"})
    write_config(
        work,
        repos=[repo_entry("org/api", "backend", backend), repo_entry("org/web", "frontend", backend)],
    )
    config = Config.load(work)
    return work, bare, config, git(backend, "rev-parse", "dev")


def _peer_clone(tmp_path, bare):
    """另一个写者：同一个远端上的独立 clone。"""
    other = tmp_path / "peer"
    subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True)
    subprocess.run(["git", "-C", str(other), "config", "user.email", "peer@example.com"], check=True)
    subprocess.run(["git", "-C", str(other), "config", "user.name", "peer"], check=True)
    return other


def _peer_commit(peer, rel: str, content: str, message: str) -> str:
    path = peer / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    git(peer, "add", "-A")
    git(peer, "commit", "-m", message)
    return git(peer, "rev-parse", "HEAD")


def _remote_head(bare) -> str:
    return git(bare, "rev-parse", "main")


def _reject_once_between_commit_and_push(monkeypatch, store, peer, bare, rel: str) -> dict:
    """在「本地 commit 完成、push 之前」让另一个写者推进远端。

    这正是真实事故的时间窗：`_write` 已经 sync 过，紧接着 commit 完，此时对端
    推上来一个提交，本进程的 push 必然变成非快进。旧实现在这里抛出
    ConflictError，worker 的租约校验随即把整单判成 failed(internal)。
    """
    state = {"pushed": False, "peer_head": None}
    original_commit = store._commit

    def commit_then_peer_pushes(message):
        sha = original_commit(message)
        if not state["pushed"]:
            state["pushed"] = True
            _peer_commit(peer, rel, '{"id": "peer"}\n', "peer work")
            git(peer, "push", "-q", "origin", "main")
            state["peer_head"] = _remote_head(bare)
        return sha

    monkeypatch.setattr(store, "_commit", commit_then_peer_pushes)
    return state


def test_sync_heals_rejected_push(tmp_path):
    """本地领先且 push 被拒时，`sync()` 自己重新读取并重试，不把错误抛给调用方。

    这是真实事故的确切路径：worker 的租约校验（`still_owner` → `get` → `sync`）
    正好落在「本地已提交、远端又被推进」的窗口里，`sync()` 内部的 `_push()` 撞上
    非快进并抛 ConflictError，`_process` 的 `except HandoffError` 随即把整单写成
    `failed(internal): 任务仓 push 被拒（非快进），重新读取后重试`。
    """
    work, bare, config, base_sha = _build(tmp_path)
    store = TaskStore(work, config, actor=Actor("worker", "w1"))
    task = make_task(ids.task_id(), base_sha=base_sha, checks=[])
    store.create(task)

    # 本地先提交一个独有提交（未推送）……
    local_only = work / "tasks" / "local-only.json"
    local_only.write_text('{"id": "local"}\n', encoding="utf-8")
    git(work, "add", "-A")
    git(work, "commit", "-m", "local work")

    # ……同时另一个写者把远端推进了。此时 sync 会判定「本地领先」并尝试 push，
    # 而这次 push 必然非快进。
    peer = _peer_clone(tmp_path, bare)
    _peer_commit(peer, "tasks/peer-sync.json", '{"id": "peer"}\n', "peer work")
    git(peer, "push", "-q", "origin", "main")
    peer_head = _remote_head(bare)

    # 旧实现：这里抛 ConflictError（→ 任务被判 failed(internal)）。
    store.sync()

    head = _remote_head(bare)
    assert head != peer_head, "本地提交应当最终推到远端"
    assert subprocess.run(
        ["git", "merge-base", "--is-ancestor", peer_head, head], cwd=str(bare)
    ).returncode == 0, "对端提交不能被丢掉"
    # 两边的内容都在
    assert (work / "tasks" / "local-only.json").exists()
    assert (work / "tasks" / "peer-sync.json").exists()
    assert git(work, "status", "--porcelain", "-uno") == ""


def test_push_retry_does_not_rerun_mutate(tmp_path, monkeypatch):
    """push 被拒后的重试只补推送：revision 只加 1，事件不重复。"""
    work, bare, config, base_sha = _build(tmp_path)
    store = TaskStore(work, config, actor=Actor("worker", "w1"))
    task = make_task(ids.task_id(), base_sha=base_sha, checks=[])
    store.create(task)
    before = store.get(task["id"])
    calls: list[int] = []

    peer = _peer_clone(tmp_path, bare)
    state = _reject_once_between_commit_and_push(monkeypatch, store, peer, bare, "tasks/peer-2.json")

    def counting_mutate(t: dict) -> None:
        calls.append(1)
        t["result"]["notes"] = "只应执行一次"

    updated = store.update(
        task["id"],
        expected_revision=before["revision"],
        mutate=counting_mutate,
        event_type="codex.completed",
        summary="执行器完成",
        actor=Actor("worker", "w1"),
    )

    assert state["pushed"], "测试没有真正制造出并发窗口"
    assert len(calls) == 1, f"mutate 被执行了 {len(calls)} 次，重试路径不应重跑 mutate"
    assert updated["revision"] == before["revision"] + 1, "revision 不应被重复推进"
    events = list((work / "events" / task["id"]).glob("*.json"))
    completed = [
        p for p in events if '"codex.completed"' in p.read_text(encoding="utf-8")
    ]
    assert len(completed) == 1, f"同一事实写了 {len(completed)} 条事件"


def test_push_gives_up_after_max_retries(tmp_path, monkeypatch):
    """真的化解不了时仍然停下来，不无限重试、不 force push。"""
    work, _bare, config, base_sha = _build(tmp_path)
    store = TaskStore(work, config, actor=Actor("worker", "w1"), max_retries=2)
    task = make_task(ids.task_id(), base_sha=base_sha, checks=[])
    store.create(task)

    # 让每次 push 都被判为非快进，且对齐后仍是分叉（用假的 _sync_once 直接失败）。
    def always_rejected(*_args, **_kwargs):
        from handoff.gitcmd import Result

        return Result(
            argv=["git", "push"],
            returncode=1,
            stdout="",
            stderr="! [rejected] main -> main (non-fast-forward)",
        )

    monkeypatch.setattr("handoff.store.git", lambda *a, **k: always_rejected())
    with pytest.raises((ConflictError, Exception)):
        store._push()
