"""store.sync() 的并发安全：不能丢弃本地已提交但未推送的状态。

面板常驻轮询和 CLI 长验收共用同一个 clone，历史上 `reset --hard origin/main`
会把对端刚写完、还没 push 出去的任务状态回滚掉，表现为重新验收时读回旧状态。
"""

from __future__ import annotations

import json
import subprocess

import pytest

from handoff.config import Config
from handoff.errors import GitError, StoreSyncError
from handoff.store import TaskStore
from helpers import git, make_bare_remote, make_store_repo, repo_entry, write_config


def _build(tmp_path):
    work, bare = make_store_repo(tmp_path)
    backend = make_bare_remote(tmp_path, "api", {"src/orders/Order.java": "class Order {}\n"})
    write_config(work, repos=[repo_entry("org/api", "backend", backend)])
    return work, bare, Config.load(work)


def _head(repo) -> str:
    return git(repo, "rev-parse", "HEAD").strip()


def _remote_head(bare) -> str:
    return git(bare, "rev-parse", "main").strip()


def _is_ancestor(repo, ancestor: str, descendant: str) -> bool:
    return subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor, descendant],
        cwd=str(repo), capture_output=True,
    ).returncode == 0


def _local_commit(work, rel: str, content: str, message: str) -> str:
    path = work / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    git(work, "add", "-A")
    git(work, "commit", "-m", message)
    return _head(work)


def test_sync_pushes_instead_of_dropping_local_commit(tmp_path):
    """本地领先远端时，sync 必须保住本地提交（而不是 reset 掉）。"""
    work, bare, config = _build(tmp_path)
    local = _local_commit(work, "tasks/local-only.json", '{"id": "local"}\n', "local work")
    assert _remote_head(bare) != local

    TaskStore(work, config).sync()

    assert _head(work) == local, "本地未推送提交被 sync 丢弃了"
    assert _remote_head(bare) == local, "sync 应把本地领先的提交推上去"


def test_sync_fast_forwards_when_local_is_behind(tmp_path):
    """本地落后且无独有提交时，正常快进到远端。"""
    work, bare, config = _build(tmp_path)
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True)
    subprocess.run(["git", "-C", str(other), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(other), "config", "user.name", "t"], check=True)
    remote_new = _local_commit(other, "tasks/from-other.json", '{"id": "other"}\n', "other work")
    subprocess.run(["git", "-C", str(other), "push", "-q", "origin", "main"], check=True)

    TaskStore(work, config).sync()

    assert _head(work) == remote_new
    assert (work / "tasks" / "from-other.json").exists()


def test_sync_rebases_diverged_history(tmp_path):
    """两边各有独有提交时用 rebase 合并，两边的提交都要保留。"""
    work, bare, config = _build(tmp_path)
    local = _local_commit(work, "tasks/mine.json", '{"id": "mine"}\n', "mine")

    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True)
    subprocess.run(["git", "-C", str(other), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(other), "config", "user.name", "t"], check=True)
    theirs = _local_commit(other, "tasks/theirs.json", '{"id": "theirs"}\n', "theirs")
    subprocess.run(["git", "-C", str(other), "push", "-q", "origin", "main"], check=True)

    TaskStore(work, config).sync()

    head = _head(work)
    assert head != local and head != theirs
    assert _is_ancestor(work, theirs, head), "远端提交丢失"
    assert (work / "tasks" / "theirs.json").exists()
    assert (work / "tasks" / "mine.json").exists()


def test_task_commit_points_at_pushed_state(tmp_path):
    """补发完成通知要的 store_commit：取已推送分支上该任务单的最后一次变更。"""
    work, _bare, config = _build(tmp_path)
    store = TaskStore(work, config)
    commit = _local_commit(work, "tasks/ho-20261117-01TEST.json", '{"id": "x"}\n', "state")
    store.sync()

    assert store.task_commit("ho-20261117-01TEST") == commit


def test_task_commit_is_empty_for_unknown_task(tmp_path):
    work, _bare, config = _build(tmp_path)
    assert TaskStore(work, config).task_commit("ho-20261117-01NOSUCH") == ""


DIRTY_PATH = "tasks/.gitkeep"  # 已跟踪文件：git status -uno 能看到它


def _uncommitted_change(work) -> None:
    """改动一个已跟踪文件，令 git status --porcelain -uno 报告 dirty。"""
    (work / DIRTY_PATH).write_text("LOCAL_UNCOMMITTED_EDIT\n", encoding="utf-8")


def test_sync_default_rejects_dirty_worktree(tmp_path):
    """默认行为不变：dirty 工作区不得 sync。"""
    work, _bare, config = _build(tmp_path)
    _uncommitted_change(work)

    with pytest.raises(GitError, match="工作区有未提交改动"):
        TaskStore(work, config).sync()
    assert (work / DIRTY_PATH).read_text(encoding="utf-8") == "LOCAL_UNCOMMITTED_EDIT\n"


def test_sync_allow_dirty_never_resets_worktree(tmp_path):
    """allow_dirty=True 只允许读写任务，绝不能 reset --hard 销毁未提交源码。"""
    work, bare, config = _build(tmp_path)
    # 让远端领先一个提交；旧实现会 checkout + reset --hard 到该提交，把本地改动冲掉。
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True)
    subprocess.run(["git", "-C", str(other), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(other), "config", "user.name", "t"], check=True)
    _local_commit(other, "tasks/from-other.json", '{"id": "other"}\n', "other work")
    subprocess.run(["git", "-C", str(other), "push", "-q", "origin", "main"], check=True)

    _uncommitted_change(work)
    TaskStore(work, config, allow_dirty=True).sync()

    # 旧实现在这里会 reset --hard 到远端，把未提交的改动清空。
    assert (work / DIRTY_PATH).read_text(encoding="utf-8") == "LOCAL_UNCOMMITTED_EDIT\n"


# --- 中断遗留的暂存索引（2026-12-02 真实事故的回归） -----------------------
#
# 进程被硬杀在「写文件 → commit」之间会留下已暂存未提交的索引。旧实现把它当成
# 「人的未提交改动」，于是每个 sync 都抛 git_error：面板自动推进、CLI show、验收、
# 合并全部停摆（ho-20261202-01M8T5HARB0NZFNVGJ3ZS03TFB 因此卡了两小时）。
# 现在的行为是**补提交**（绝不丢弃），并且只在能证明「是崩溃遗留」时才动手。


def _stage(work, rel: str, content: str) -> None:
    path = work / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    git(work, "add", rel)


def test_sync_commits_interrupted_staged_change_and_pushes(tmp_path):
    """崩溃遗留的暂存改动被补成一次提交并推上去，随后 sync 恢复正常。"""
    work, bare, config = _build(tmp_path)
    _stage(work, "tasks/ho-20261202-01STAGED00000000000000.json", '{"id": "staged"}\n')
    before = _head(work)

    TaskStore(work, config).sync()

    # 内容原样进了提交，没有被丢弃
    after = _head(work)
    assert after != before
    assert _is_ancestor(work, before, after)
    assert git(work, "status", "--porcelain", "-uno").strip() == ""
    assert git(work, "show", f"{after}:tasks/ho-20261202-01STAGED00000000000000.json").strip() == '{"id": "staged"}'
    # 补提交之后照常推送，远端拿到了这份状态
    assert _remote_head(bare) == after


def test_sync_refuses_to_commit_staged_files_outside_store_dirs(tmp_path):
    """暂存区里有任务目录以外的文件：不是本层写的，宁可报错也不乱提交。"""
    work, _bare, config = _build(tmp_path)
    _stage(work, "src/orders/Order.java", "class Order { int x; }\n")
    before = _head(work)

    with pytest.raises(GitError, match="工作区有未提交改动"):
        TaskStore(work, config).sync()
    assert _head(work) == before
    assert (work / "src/orders/Order.java").read_text(encoding="utf-8") == "class Order { int x; }\n"


def test_sync_refuses_when_worktree_has_unstaged_edits_too(tmp_path):
    """暂存之外还有未暂存改动：说明有人在编辑工作区，不能把两件事混成一个提交。"""
    work, _bare, config = _build(tmp_path)
    _stage(work, "tasks/ho-20261202-01MIXED000000000000000.json", '{"id": "mixed"}\n')
    # 再改一个已跟踪文件但不暂存
    (work / DIRTY_PATH).write_text("LOCAL_UNCOMMITTED_EDIT\n", encoding="utf-8")
    before = _head(work)

    with pytest.raises(GitError, match="工作区有未提交改动"):
        TaskStore(work, config).sync()
    assert _head(work) == before
    assert (work / DIRTY_PATH).read_text(encoding="utf-8") == "LOCAL_UNCOMMITTED_EDIT\n"


# --- 语义重复分叉的自动化解(2026-11-30 真实事故的回归) ---------------------

DUP_TASK_ID = "ho-20261130-01DUP000000000000000000000"
OTHER_TASK_ID = "ho-20261130-01DUP000000000000000000001"
BASE_EVENT = "01M8NX5AAAAAAAAAAAAAAAAAA0"
PEER_EVENT = "01M8NX5DFGJ42R6W43EZV4PZ03"
MINE_EVENT = "01M8NX5B6YH0T5CNZN9ZKHM17W"


def _task_snapshot(revision, updated_at, *, status="verified", note=""):
    return {
        "schema_version": 1,
        "id": DUP_TASK_ID,
        "revision": revision,
        "status": status,
        "updated_at": updated_at,
        "notes": note,
    }


def _verification_event(event_id, occurred_at, *, task_revision=12, summary="2 项检查全部通过", to_status="verified"):
    return {
        "schema_version": 1,
        "event_id": event_id,
        "task_id": DUP_TASK_ID,
        "task_revision": task_revision,
        "type": "verification.completed",
        "occurred_at": occurred_at,
        "summary": summary,
        "from_status": "verifying",
        "to_status": to_status,
    }


def _write_json(root, rel, payload):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    # 单行 JSON:任何一处改动都落在同一行,rebase 必定冲突——这正是事故的形态。
    path.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")


def _commit_all(root, message):
    git(root, "add", "-A")
    git(root, "commit", "-m", message)
    return _head(root)


def _peer_clone(tmp_path, bare):
    other = tmp_path / "peer"
    subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True)
    subprocess.run(["git", "-C", str(other), "config", "user.email", "peer@example.com"], check=True)
    subprocess.run(["git", "-C", str(other), "config", "user.name", "peer"], check=True)
    return other


def _duplicate_divergence(work, bare, tmp_path, *, mine, mine_event):
    """造出"两端各写一遍同一次验收"的分叉,返回本地独有提交的 sha。"""
    _write_json(work, f"tasks/{DUP_TASK_ID}.json", _task_snapshot(11, "2026-11-30T09:39:00Z", status="verifying"))
    _write_json(
        work,
        f"events/{DUP_TASK_ID}/{BASE_EVENT}.json",
        _verification_event(BASE_EVENT, "2026-11-30T09:39:05Z", task_revision=11, summary="开始验收", to_status="verifying"),
    )
    _commit_all(work, "r11 verifying")
    git(work, "push", "-q", "origin", "main")

    peer = _peer_clone(tmp_path, bare)
    _write_json(peer, f"tasks/{DUP_TASK_ID}.json", _task_snapshot(12, "2026-11-30T09:39:19Z"))
    _write_json(peer, f"events/{DUP_TASK_ID}/{PEER_EVENT}.json", _verification_event(PEER_EVENT, "2026-11-30T09:39:19Z"))
    _commit_all(peer, "peer r12")
    git(peer, "push", "-q", "origin", "main")

    _write_json(work, f"tasks/{DUP_TASK_ID}.json", mine)
    _write_json(work, f"events/{DUP_TASK_ID}/{MINE_EVENT}.json", mine_event)
    return _commit_all(work, "mine r12")


def test_sync_auto_resolves_duplicate_verification_divergence(tmp_path):
    """两端各写一遍同一次验收(只差时间与 event_id):自动对齐,不再卡死整条链路。"""
    work, bare, config = _build(tmp_path)
    local = _duplicate_divergence(
        work,
        bare,
        tmp_path,
        mine=_task_snapshot(12, "2026-11-30T09:39:16Z"),
        mine_event=_verification_event(MINE_EVENT, "2026-11-30T09:39:16Z"),
    )

    TaskStore(work, config).sync()

    assert _head(work) == _remote_head(bare), "应当对齐到远端"
    assert (work / "events" / DUP_TASK_ID / f"{PEER_EVENT}.json").exists(), "远端事件不能被丢"
    assert not (work / "events" / DUP_TASK_ID / f"{MINE_EVENT}.json").exists(), "重复事件应当被丢弃"
    refs = git(work, "for-each-ref", "--format=%(refname)", "refs/handoff-backup").splitlines()
    assert len(refs) == 1, f"被丢弃的提交必须留备份引用,实际 {refs}"
    assert git(work, "rev-parse", refs[0]) == local


def test_sync_still_refuses_a_real_divergence(tmp_path):
    """同一 revision 上结论不同(远端 verified、本地 failed)是真冲突,必须人工处理。"""
    work, bare, config = _build(tmp_path)
    local = _duplicate_divergence(
        work,
        bare,
        tmp_path,
        mine=_task_snapshot(12, "2026-11-30T09:39:16Z", status="failed", note="本地这一轮没过"),
        mine_event=_verification_event(MINE_EVENT, "2026-11-30T09:39:16Z", summary="验收失败:orders", to_status="failed"),
    )

    with pytest.raises(GitError, match="人工处理"):
        TaskStore(work, config).sync()

    assert _head(work) == local, "真冲突时不能丢本地提交"
    assert git(work, "for-each-ref", "--format=%(refname)", "refs/handoff-backup").splitlines() == []


def test_sync_keeps_local_only_new_files(tmp_path):
    """本地独有的新任务单是真实信息:同一分叉里只要有一个,就必须人工处理。"""
    work, bare, config = _build(tmp_path)
    _duplicate_divergence(
        work,
        bare,
        tmp_path,
        mine=_task_snapshot(12, "2026-11-30T09:39:16Z"),
        mine_event=_verification_event(MINE_EVENT, "2026-11-30T09:39:16Z"),
    )
    _write_json(work, f"tasks/{OTHER_TASK_ID}.json", {"id": OTHER_TASK_ID, "revision": 1})
    local = _commit_all(work, "another task")

    with pytest.raises(GitError, match="人工处理"):
        TaskStore(work, config).sync()

    assert _head(work) == local
    assert (work / "tasks" / f"{OTHER_TASK_ID}.json").exists()


# --- 远端不可达的等待预算（2026-12-17 晚间 box-server-local 闪断的回归） -----
#
# 交接仓远端闪断时，sync 直接抛 "git fetch 失败" 会让执行到一半的任务被判
# failed(workspace) 整单重做。现在的行为：在 sync_wait_seconds 预算内原地
# 等待重试，预算耗尽才抛 StoreSyncError（仍是 GitError 子类，旧调用方不受
# 影响，worker 据此写 retryable 失败而不是按死任务）。


def test_sync_waits_out_transient_remote_failure(tmp_path, monkeypatch):
    """远端暂不可达时在预算内原地重试，恢复后 sync 正常完成。"""
    work, _bare, config = _build(tmp_path)
    store = TaskStore(work, config, sync_wait_seconds=60)
    assert store.sync_wait_seconds == 60
    real_sync_once = store._sync_once
    attempts = {"n": 0}
    sleeps: list[float] = []
    monkeypatch.setattr("handoff.store.time.sleep", lambda s: sleeps.append(s))

    def flaky_sync_once(*, push: bool = True) -> None:
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise StoreSyncError("git fetch 失败", stderr="ssh: connect failed", returncode=255)
        return real_sync_once(push=push)

    monkeypatch.setattr(store, "_sync_once", flaky_sync_once)
    store.sync()

    assert attempts["n"] == 3, "预算内必须重试到恢复为止"
    assert sleeps, "重试之间必须有退避等待"


def test_sync_raises_after_wait_budget_exhausted(tmp_path, monkeypatch):
    """预算耗尽后抛 StoreSyncError：仍是 GitError 子类，code=store_sync。"""
    work, _bare, config = _build(tmp_path)
    store = TaskStore(work, config, sync_wait_seconds=0)
    monkeypatch.setattr("handoff.store.time.sleep", lambda _s: None)
    monkeypatch.setattr(
        store,
        "_sync_once",
        lambda *, push=True: (_ for _ in ()).throw(StoreSyncError("git fetch 失败")),
    )

    with pytest.raises(StoreSyncError) as excinfo:
        store.sync()
    assert isinstance(excinfo.value, GitError)
    assert excinfo.value.code == "store_sync"


def test_sync_once_maps_fetch_failure_to_store_sync_error(tmp_path, monkeypatch):
    """sync 的 fetch 失败必须映射成 StoreSyncError（而不是普通 GitError）。"""
    work, _bare, config = _build(tmp_path)
    store = TaskStore(work, config)

    import handoff.store as store_module

    original_git = store_module.git  # monkeypatch 前先留真身：替身的 pass-through 若
    # 再调 store_module.git 会撞上已被替换的自己，无限递归。

    def failing_git(root, *args, **kwargs):
        if args[:2] == ("fetch", "--prune"):
            from handoff.gitcmd import Result

            return Result(argv=["git", *args], returncode=128, stdout="", stderr="ssh: connect failed")
        return original_git(root, *args, **kwargs)

    monkeypatch.setattr(store_module, "git", failing_git)
    with pytest.raises(StoreSyncError):
        store._sync_once()
