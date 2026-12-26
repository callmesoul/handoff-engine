"""worker 端到端（假 codex + 本地 bare 远端 + 假托管平台）。"""

from __future__ import annotations

import threading

import pytest

from handoff import ids, schema
from handoff.config import Config
from handoff.store import Actor, TaskStore
from handoff.worker import Worker, WorkerOptions
from helpers import (
    FakeCodex,
    FakeHost,
    git,
    load_json,
    make_bare_remote,
    make_store_repo,
    make_task,
    repo_entry,
    write_config,
)


def test_notification_arriving_during_empty_sync_is_not_lost():
    """无轮询模式下，sync 之后到达的信号必须触发下一轮，不能永久睡死。"""
    worker = Worker.__new__(Worker)
    worker.options = WorkerOptions(worker_id="w1", poll_interval_seconds=0)
    worker._evidence_interval = lambda: 1.0
    worker.log = lambda _message: None
    worker.wake_event = threading.Event()
    calls = []

    def run_once():
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            worker.wake_event.set()
            return None
        raise KeyboardInterrupt

    worker.run_once = run_once
    with pytest.raises(KeyboardInterrupt):
        worker.run_forever()
    assert calls == [1, 2]


def test_listen_only_timeout_refreshes_deployment_without_claiming_tasks(monkeypatch):
    worker = Worker.__new__(Worker)
    worker.options = WorkerOptions(worker_id="w1", poll_interval_seconds=0)
    worker._evidence_interval = lambda: 1.0
    worker.log = lambda _: None
    worker.wake_event = threading.Event()
    calls = []
    monkeypatch.setattr(worker.wake_event, "wait", lambda timeout: len(calls) > 1)

    def run_once():
        calls.append("claim")
        if len(calls) > 1:
            raise KeyboardInterrupt

    worker.run_once = run_once
    worker._refresh_deployment_evidence = lambda *, sync: calls.append(("deployment", sync))
    with pytest.raises(KeyboardInterrupt):
        worker.run_forever()
    assert calls == ["claim", ("deployment", True), "claim"]


def build(tmp_path, *, checks=None, migration=None, host="github"):
    work, _bare = make_store_repo(tmp_path)
    backend = make_bare_remote(
        tmp_path,
        "api",
        {"src/orders/Order.java": "class Order {}\n", "README.md": "# api\n"},
    )
    write_config(
        work,
        repos=[
            repo_entry("org/api", "backend", backend, host=host),
            repo_entry("org/web", "frontend", backend),
        ],
        checks=checks,
    )
    config = Config.load(work)
    base_sha = git(backend, "rev-parse", "dev")
    store = TaskStore(work, config, actor=Actor("worker", "w1"))
    task = make_task(ids.task_id(), base_sha=base_sha, migration=migration)
    store.create(task)
    return work, config, backend, store, task


def make_worker(
    work,
    config,
    store,
    backend,
    *,
    codex=None,
    host=None,
    auto_merge=False,
    merge_timeout=1800,
):
    options = WorkerOptions(
        worker_id="w1",
        lease_seconds=900,
        auto_merge=auto_merge,
        heartbeat_interval_seconds=9999,
        poll_interval_seconds=0,
        merge_timeout_seconds=merge_timeout,
    )
    return Worker(
        work,
        config,
        options,
        store=store,
        codex=codex or FakeCodex(),
        host=host or FakeHost(remotes={"org/api": backend}),
        logger=lambda _msg: None,
    )


@pytest.mark.parametrize("scenario", ["normal", "missing", "unignored", "force-added"])
def test_worker_initializes_saved_local_worktree_config(tmp_path, scenario):
    from pathlib import Path

    work, _bare = make_store_repo(tmp_path)
    tracked = {"src/orders/Order.java": "class Order {}\n"}
    if scenario != "unignored":
        tracked[".gitignore"] = "/.env\n"
    backend = make_bare_remote(tmp_path, "api", tracked)
    write_config(work, repos=[repo_entry("org/api", "backend", backend), repo_entry("org/web", "frontend", backend)])
    source = tmp_path / "dev-config"
    source.mkdir()
    if scenario != "missing":
        (source / ".env").write_text("EXAMPLE=test-only\n", encoding="utf-8")
    (source / "not-allowlisted.txt").touch()
    (work / "config" / "local.yaml").write_text(
        f"worktree_configs:\n  org/api:\n    source_dir: '{source.as_posix()}'\n    files: [.env]\n",
        encoding="utf-8",
    )
    config = Config.load(work)
    store = TaskStore(work, config, actor=Actor("worker", "w1"))
    task = store.create(make_task(ids.task_id(), base_sha=git(backend, "rev-parse", "dev")))

    class CheckingCodex(FakeCodex):
        def run(self, worktree, *args, **kwargs):
            path = Path(worktree)
            assert (path / ".env").read_text(encoding="utf-8") == "EXAMPLE=test-only\n"
            assert not (path / "not-allowlisted.txt").exists()
            if scenario == "force-added":
                git(path, "add", "-f", "--", ".env")
            return super().run(worktree, *args, **kwargs)

    codex = CheckingCodex({"src/orders/Status.java": "enum Status { OPEN }\n"})
    worker = make_worker(work, config, store, backend, codex=codex)
    worker.run_once()
    current = store.get(task["id"])
    if scenario == "normal":
        assert current["status"] == "awaiting_merge"
        assert current["result"]["changed_paths"] == ["src/orders/Status.java"]
    else:
        assert current["status"] == "failed"
        assert ".env" in current["failure"]["message"]
        assert "EXAMPLE=test-only" not in current["failure"]["message"]
        assert bool(codex.calls) == (scenario == "force-added")


@pytest.mark.parametrize("scenario", ["edited", "no_change", "protected_file"])
def test_approved_conversation_creates_only_a_review_delivery(tmp_path, scenario):
    from pathlib import Path

    from handoff.conversation import ConversationStore
    from handoff.errors import ConflictError

    work, _, backend, store, task = build(tmp_path)
    parent_id = task["id"]
    original_sha = task["target"]["base_sha"]
    store.claim(parent_id, worker_id="w1", base_sha=original_sha)
    store.fail(parent_id, stage="codex", message="original failure")
    parent = ConversationStore(store).task_snapshot(parent_id)

    # Advance the remote base, so using the parent's original base clearly fails.
    seed = tmp_path / "new-base"
    git(tmp_path, "clone", "--branch", "dev", str(backend), str(seed))
    git(seed, "config", "user.name", "Test")
    git(seed, "config", "user.email", "test@example.com")
    (seed / ".gitignore").write_text("/.env\n", encoding="utf-8")
    git(seed, "add", ".gitignore")
    git(seed, "commit", "-m", "fresh baseline")
    git(seed, "push", "origin", "dev")
    baseline = git(backend, "rev-parse", "dev")
    assert baseline != original_sha

    config_dir = tmp_path / "worktree-secrets"
    config_dir.mkdir()
    (config_dir / ".env").write_text("TEST_ONLY_VALUE=not_for_agent\n", encoding="utf-8")
    (work / "config" / "local.yaml").write_text(
        f"worktree_configs:\n  org/api:\n    source_dir: '{config_dir.as_posix()}'\n    files: [.env]\n",
        encoding="utf-8",
    )
    config = Config.load(work)
    store = TaskStore(work, config, actor=Actor("worker", "w1"))
    conv = ConversationStore(store)
    msg = conv.submit(parent_id, request_id="change-1", kind="change", text="Private frontend request")
    reservation = conv.approve_change(parent_id, message_id=msg["id"], worker_id="w1",
                                       session_id="session-original", parent_attempt=1)
    assert reservation is not None
    child_id = reservation["delivery"]["task_id"]
    settings = {"edited": {"src/orders/Status.java": "class Status {}\n"}, "no_change": {},
                "protected_file": {"src/orders/migrations/V2.java": "class Migration {}\n"}}

    class StrictDsh(FakeCodex):
        name = "dsh"
        strict_resume = True

        def run(self, worktree, prompt, **kwargs):
            assert Path(worktree) == work / ".handoff-run" / "worktrees" / child_id / "attempt-1"
            assert git(Path(worktree), "rev-parse", "HEAD") == baseline
            assert not (Path(worktree) / ".env").exists()
            assert "Private frontend request" in prompt
            return super().run(worktree, prompt, **kwargs)

    runner = StrictDsh(settings[scenario], message="Private model response")
    host = FakeHost(remotes={"org/api": backend})
    ordinary = make_worker(work, config, store, backend)
    assert ordinary.run_once() is None
    with pytest.raises(ConflictError):
        ordinary.claim_and_process(child_id)
    worker = make_worker(work, config, store, backend, codex=runner, host=host)
    worker.options.auto_retry = False
    worker.claim_and_process(child_id, conversation_claim_id=reservation["claim_id"])
    child = conv.task_snapshot(child_id)
    assert len(runner.calls) == 1
    assert conv.task_snapshot(parent_id) == parent
    assert child["target"]["base_sha"] == baseline
    assert not host.auto_merge_calls
    if scenario == "edited":
        assert child["status"] == "awaiting_merge"
        assert child["result"]["executor_session_id"] is None
        pr = next(iter(host.prs.values()))
        assert pr["base"] == "dev"
        assert parent_id in pr["body"]
        assert "Private" not in pr["body"]
    else:
        assert not host.prs
        if scenario == "no_change":
            assert child["status"] == "delivered", child["failure"]
            assert child["deployment"]["target_sha"] is None
        else:
            assert child["status"] == "failed"
            assert child["failure"]["stage"] == "gate"


def test_worker_delivers_branch_and_pr(tmp_path):
    work, config, backend, store, task = build(tmp_path)
    codex = FakeCodex({"src/orders/Status.java": "enum Status { OPEN }\n"})
    worker = make_worker(work, config, store, backend, codex=codex)

    processed = worker.run_once()
    assert processed == task["id"]

    current = store.get(task["id"])
    assert current["status"] == "awaiting_merge"
    assert current["result"]["pr_url"].startswith("https://github.com/org/api/pull/")
    assert len(current["result"]["head_sha"]) == 40
    assert current["result"]["changed_paths"] == ["src/orders/Status.java"]

    branch = current["result"]["branch"]
    assert branch == f"codex/{task['id']}/attempt-1"
    pushed = git(backend, "rev-parse", f"refs/heads/{branch}")
    assert pushed == current["result"]["head_sha"]

    # prompt 里必须带范围与「不可信数据」约束
    prompt = codex.calls[0]["prompt"]
    assert "src/orders/**" in prompt
    assert "不可信数据" in prompt


def test_worker_accepts_executor_that_committed_itself(tmp_path):
    """执行器自己 commit 后，worker 仍要能推送并建 PR。

    新版 prompt 不再禁止 `git commit`（只禁止合并与改写历史）。执行器一旦自行
    提交，工作区就干净了，`stage_and_commit` 的 `diff --cached` 为空——旧实现
    在这里抛 ExecutionError("没有可提交的改动")，整单判 failed，已改好的代码
    连同 PR 一起丢掉。
    """
    work, config, backend, store, task = build(tmp_path)

    class SelfCommittingCodex(FakeCodex):
        """写文件并自己提交，模拟新版 prompt 下的执行器行为。"""

        def run(self, worktree, prompt, *, task_id, attempt, cancel_event=None):
            outcome = super().run(
                worktree, prompt, task_id=task_id, attempt=attempt, cancel_event=cancel_event
            )
            git(worktree, "add", "-A")
            git(worktree, "commit", "-m", "executor: 自己提交")
            self.self_commit_sha = git(worktree, "rev-parse", "HEAD")
            return outcome

    codex = SelfCommittingCodex({"src/orders/Status.java": "enum Status { OPEN }\n"})
    worker = make_worker(work, config, store, backend, codex=codex)
    worker.run_once()

    current = store.get(task["id"])
    assert current["status"] == "awaiting_merge", current.get("failure")
    # 复用的是执行器那次提交，没有再叠一个空提交。
    assert current["result"]["head_sha"] == codex.self_commit_sha
    assert current["result"]["pr_url"].startswith("https://github.com/org/api/pull/")
    pushed = git(backend, "rev-parse", f"refs/heads/{current['result']['branch']}")
    assert pushed == codex.self_commit_sha


def test_worker_accepts_heartbeat_during_workspace_prepare(tmp_path, monkeypatch):
    from handoff.workspace import Workspace

    work, config, backend, store, task = build(tmp_path)
    original_prepare = Workspace.prepare

    def prepare_with_heartbeat(workspace, base_sha):
        path = original_prepare(workspace, base_sha)
        # 模拟首次克隆耗时较长，租约心跳已推进 revision。
        store.renew_lease(task["id"], worker_id="w1", attempt=1, lease_seconds=900)
        return path

    monkeypatch.setattr(Workspace, "prepare", prepare_with_heartbeat)
    worker = make_worker(
        work, config, store, backend,
        codex=FakeCodex({"src/orders/Status.java": "enum Status { OPEN }\n"}),
    )
    worker.run_once()
    current = store.get(task["id"])
    assert current["status"] == "awaiting_merge"
    assert current["failure"] is None


def test_worker_pins_missing_base_sha_when_claiming(tmp_path):
    work, config, backend, store, task = build(tmp_path)

    # 重建一张前端无后端权限时创建的任务：open 阶段不带 base_sha。
    second = make_task(ids.task_id(), base_sha=None)
    store.create(second)
    worker = make_worker(
        work,
        config,
        store,
        backend,
        codex=FakeCodex({"src/orders/Status.java": "enum Status { OPEN }\n"}),
    )

    # 先处理较早的任务，再处理延迟固定基线的任务。
    worker.run_once()
    worker.run_once()
    current = store.get(second["id"])
    assert current["target"]["base_sha"] == git(backend, "rev-parse", "dev")

    events = [load_json(p) for p in sorted((work / "events" / second["id"]).glob("*.json"))]
    claim = next(event for event in events if event["type"] == "claim.acquired")
    assert claim["metadata"]["base_sha"] == current["target"]["base_sha"]
    assert claim["metadata"]["base_ref"] == "dev"


def test_worker_rejects_path_outside_scope(tmp_path):
    work, config, backend, store, task = build(tmp_path)
    codex = FakeCodex({"src/payments/Refund.java": "class Refund {}\n"})
    worker = make_worker(work, config, store, backend, codex=codex)

    worker.run_once()
    current = store.get(task["id"])
    assert current["status"] == "failed"
    assert current["failure"]["stage"] == "gate"
    assert "src/payments/Refund.java" in current["failure"]["message"]

    # 分支没有推上去，远端保持干净
    remote_branches = git(backend, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    assert not any("attempt-1" in b for b in remote_branches.splitlines())


def test_worker_delivers_no_change_as_noop(tmp_path):
    """执行器报告完成但无改动：按「无改动交付」走到 delivered，而不是 gate 失败。

    只读验证类任务（冒烟、行为确认、契约核对）本来就不产生改动；
    判 gate 失败会让这类任务永远进不到 deployed，deliver 连入口都没有。
    """
    work, config, backend, store, task = build(tmp_path)
    worker = make_worker(work, config, store, backend, codex=FakeCodex(files={}))
    worker.run_once()
    current = store.get(task["id"])

    assert current["status"] == "delivered"
    assert current["failure"] is None
    # 不造空提交、不推分支、不建 PR
    assert current["result"]["head_sha"] is None
    assert current["result"]["pr_number"] is None
    assert current["result"]["changed_paths"] == []
    assert current["result"]["branch"] is None
    # 交付目标取基线，供 deliver 做部署对齐
    base_sha = current["target"]["base_sha"]
    assert current["deployment"]["target_sha"] == base_sha
    # 无改动没有合并提交，不能拿基线冒充 merge_sha
    assert current["result"]["merge_sha"] is None
    # 未写 verified：验收仍要 deliver 实跑 checks
    assert current["status"] != "verified"

    # 分支没有被推上去，远端保持干净
    remote_branches = git(backend, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    assert not any("attempt-1" in b for b in remote_branches.splitlines())


def test_worker_marks_codex_failure(tmp_path):
    work, config, backend, store, task = build(tmp_path)
    worker = make_worker(work, config, store, backend, codex=FakeCodex(status="failed", message="模型拒答"))
    worker.run_once()
    current = store.get(task["id"])
    assert current["status"] == "failed"
    assert current["failure"]["stage"] == "codex"

    events = [load_json(p) for p in sorted((work / "events" / task["id"]).glob("*.json"))]
    assert any(e["type"] == "codex.failed" for e in events)


def test_worker_detects_secret_marker(tmp_path):
    work, config, backend, store, task = build(tmp_path)
    codex = FakeCodex({"src/orders/Config.java": 'String key = "ghp_abcdefghijklmnopqrstuvwxyz";\n'})
    worker = make_worker(work, config, store, backend, codex=codex)
    worker.run_once()
    current = store.get(task["id"])
    assert current["status"] == "failed"
    assert "凭据特征" in current["failure"]["message"]


def test_auto_merge_blocked_by_migration(tmp_path):
    migration = {
        "required": True,
        "backward_compatible": False,
        "plan": "加列 status",
        "rollback": "drop column",
        "manual_approval_required": True,
    }
    work, config, backend, store, task = build(tmp_path, migration=migration)
    host = FakeHost(merged=True, remotes={"org/api": backend})
    worker = make_worker(work, config, store, backend, host=host, auto_merge=True)

    worker.run_once()
    current = store.get(task["id"])
    assert current["status"] == "awaiting_merge"
    assert host.auto_merge_calls == []
    assert current["result"]["merge_sha"] is None
    # 「为什么没合」必须留在交接仓里，而不是只在 worker 的内存日志里
    blocked = [e for e in _events(work, task["id"]) if e["type"] == "merge.blocked"]
    assert blocked, "gate 未通过时必须写 merge.blocked 事件"
    assert "迁移" in blocked[-1]["summary"]


def _events(work, task_id):
    return [
        load_json(path)
        for path in sorted((work / "events" / task_id).glob("*.json"))
    ]


def _awaiting_merge(tmp_path):
    """先把一单交付到 awaiting_merge（不自动合并），供合并相关测试复用。

    返回创建该 PR 的 host：合并相关的断言必须看同一个 FakeHost，
    换一个就查不到那张 PR 了。
    """
    work, config, backend, store, task = build(tmp_path)
    host = FakeHost(merged=False, remotes={"org/api": backend})
    worker = make_worker(work, config, store, backend, host=host, auto_merge=False)
    worker.run_once()
    current = store.get(task["id"])
    assert current["status"] == "awaiting_merge", current.get("failure")
    assert current["result"]["pr_number"]
    return work, config, backend, store, current, host


def test_merge_skipped_by_lock_is_deferred_and_visible(tmp_path):
    """合流锁被别的任务占着时，不能只写一行内存日志就永久放弃。

    2026-12-02 的真实事故：PR #24 与 #25 同时交付，后一单拿不到锁直接跳过，
    之后再也没有任何路径重试，任务停在 awaiting_merge 两小时。现在必须落下
    推迟记录（含下次重试时刻）和 merge.deferred 事件。
    """
    from handoff.merge_serial import read_deferrals, try_merge_lock

    work, config, backend, store, task, host = _awaiting_merge(tmp_path)
    host.should_merge = True
    worker = make_worker(work, config, store, backend, host=host, auto_merge=True)

    # 另一个任务正持有合流锁
    with try_merge_lock(work) as acquired:
        assert acquired
        worker._try_auto_merge(task["id"], config.repo("org/api"), host)

    assert host.auto_merge_calls == [], "没拿到锁时不应调用平台合并"
    deferred = read_deferrals(work)
    assert task["id"] in deferred
    assert deferred[task["id"]]["attempts"] == 1
    assert deferred[task["id"]]["next_at"]
    events = _events(work, task["id"])
    assert any(e["type"] == "merge.deferred" for e in events), "推迟必须留痕"


def test_deferred_merge_is_retried_when_due(tmp_path):
    """推迟到期后 `_settle_merge_again` 会真的再试一次并合并成功。"""
    from handoff.merge_serial import note_deferral, read_deferrals

    work, config, backend, store, task, host = _awaiting_merge(tmp_path)
    host.should_merge = True
    worker = make_worker(work, config, store, backend, host=host, auto_merge=True)

    # 先伪造一次「没合上」的推迟记录，并把重试时刻设到过去
    note_deferral(work, task["id"], reason="另一任务正在合并分支", next_at="2020-01-01T00:00:00Z")
    worker._settle_merge_again(task["id"], config.repo("org/api"))

    assert host.auto_merge_calls == [1], "到期后必须真的重试合并"
    current = store.get(task["id"])
    assert current["status"] == "merged"
    assert task["id"] not in read_deferrals(work), "合并成功后要清掉推迟记录"


def test_deferred_merge_waits_until_due(tmp_path):
    """还没到重试时刻就不要再打平台（避免每轮都撞同一把锁）。"""
    from handoff.merge_serial import note_deferral

    work, config, backend, store, task, host = _awaiting_merge(tmp_path)
    host.should_merge = True
    worker = make_worker(work, config, store, backend, host=host, auto_merge=True)

    note_deferral(work, task["id"], reason="另一任务正在合并分支", next_at="2099-01-01T00:00:00Z")
    worker._settle_merge_again(task["id"], config.repo("org/api"))

    assert host.auto_merge_calls == []
    assert store.get(task["id"])["status"] == "awaiting_merge"


def test_auto_merge_records_merge_sha(tmp_path):
    work, config, backend, store, task = build(tmp_path)
    host = FakeHost(merged=True, remotes={"org/api": backend})
    worker = make_worker(work, config, store, backend, host=host, auto_merge=True)

    worker.run_once()
    current = store.get(task["id"])
    assert host.auto_merge_calls == [1]
    assert current["status"] == "merged"
    assert current["result"]["merge_sha"] == "b" * 40
    assert current["deployment"]["target_sha"] == "b" * 40
    assert schema.errors_for("task", current) == []


def test_a_failing_merge_does_not_kill_a_delivered_task(tmp_path):
    """合并这一步失败不能把已经交付的任务判死。

    代码推上去了、PR 也建好了，只是合并出错（平台不支持 auto-merge、权限不足、
    网络抖动）。判死会让人以为「这单没交上去」而重跑一遍，白烧一轮额度；
    正确的结果是留在 awaiting_merge，等人「恢复推进」。
    """
    from handoff.errors import ExecutionError

    work, config, backend, store, task = build(tmp_path)

    class BrokenMergeHost(FakeHost):
        def enable_auto_merge(self, repo, number, *, method="squash"):
            raise ExecutionError("Auto-merge is not allowed for this repository")

    host = BrokenMergeHost(merged=True, remotes={"org/api": backend})
    worker = make_worker(work, config, store, backend, host=host, auto_merge=True)

    worker.run_once()
    current = store.get(task["id"])
    # 交付没被撤销，也没有被写成 failed
    assert current["status"] == "awaiting_merge", current.get("failure")
    assert current["result"]["pr_number"]
    assert schema.errors_for("task", current) == []


def test_a_merge_that_never_lands_leaves_the_pr_open(tmp_path):
    """gate 没过 / 平台拒绝时任务停在 awaiting_merge，不写 merged。"""
    work, config, backend, store, task = build(tmp_path)
    host = FakeHost(merged=False, remotes={"org/api": backend})
    worker = make_worker(work, config, store, backend, host=host, auto_merge=True, merge_timeout=0)

    worker.run_once()
    current = store.get(task["id"])
    assert current["status"] == "awaiting_merge"
    assert current["result"]["merge_sha"] is None


def test_worker_uses_local_host_from_repo_config(tmp_path):
    """仓库配 host=local 时，worker 自己构造 LocalHost，不碰网络。"""
    work, config, backend, store, task = build(tmp_path, host="local")
    worker = Worker(
        work,
        config,
        WorkerOptions(worker_id="w1", lease_seconds=900, heartbeat_interval_seconds=9999),
        store=store,
        codex=FakeCodex({"src/orders/Status.java": "enum Status { OPEN }\n"}),
        logger=lambda _m: None,
    )
    worker.run_once()

    current = store.get(task["id"])
    assert current["status"] == "awaiting_merge"
    assert current["result"]["pr_url"].startswith("local://org/api/pr/")

    pr_file = work / ".handoff-run" / "local-prs" / "org__api" / "pr-1.json"
    assert pr_file.is_file()
    payload = load_json(pr_file)
    assert payload["head"] == current["result"]["branch"]
    assert payload["note"].startswith("本地沙箱")


def test_local_host_refuses_fake_merge(tmp_path):
    from handoff.errors import ExecutionError
    from handoff.git_host import LocalHost

    host = LocalHost(tmp_path)
    pr = host.create_pr("local/api", head="b", base="dev", title="t", body="b")
    assert host.get_pr("local/api", pr.number).state == "OPEN"
    with pytest.raises(ExecutionError):
        host.enable_auto_merge("local/api", pr.number)


def test_task_file_stays_schema_valid_after_full_run(tmp_path):
    work, config, backend, store, task = build(tmp_path)
    worker = make_worker(work, config, store, backend)
    worker.run_once()
    on_disk = load_json(work / "tasks" / f"{task['id']}.json")
    assert schema.errors_for("task", on_disk) == []

    events = [load_json(p) for p in (work / "events" / task["id"]).glob("*.json")]
    assert all(schema.errors_for("event", e) == [] for e in events)
    types = [e["type"] for e in events]
    assert "codex.started" in types and "codex.completed" in types


def test_worker_self_heals_id_placeholder_in_expected_path(tmp_path, monkeypatch):
    """上游漏替换 openapi_diff.expected_path 的 <id> 时，worker 认领前自愈并落库。

    回归：前端 handoff 生成的任务单只有 contract.path 换了真实 id，
    acceptance.checks[].expected_path 仍写 contracts/<id>/...，worker 认领时
    schema 校验报「仍含 <id> 占位」直接跳过，任务卡死。现在认领前自愈。
    """
    work, config, backend, store, task = build(tmp_path)
    task_id = task["id"]
    # build 已建任务；直接改磁盘文件模拟上游漏替换（store.create 会拒绝含占位）
    raw = store._read(task_id)
    raw["acceptance"]["checks"] = [
        {
            "id": "contract",
            "type": "openapi_diff",
            "expected_path": "contracts/<id>/spec.openapi.yaml",
            "actual_url": "{base_url}/openapi.json",
        }
    ]
    store._atomic_write(store.task_path(task_id), raw)
    # 测试里不让 sync 把未提交的模拟改动 reset 掉
    monkeypatch.setattr(store, "sync", lambda: None)
    # 契约真实文件放到替换后的路径
    contract = work / "contracts" / task_id / "spec.openapi.yaml"
    contract.parent.mkdir(parents=True, exist_ok=True)
    contract.write_text("openapi: 3.0.0\ninfo:\n  title: t\n  version: '1'\npaths: {}\n", encoding="utf-8")

    worker = make_worker(work, config, store, backend)
    loaded = store.get(task_id)
    assert any(
        "<id>" in str(c.get("expected_path", "")) for c in loaded["acceptance"]["checks"]
    ), "前置条件：任务单应含占位"

    healed = worker._self_heal_placeholders(loaded)
    expected = f"contracts/{task_id}/spec.openapi.yaml"
    assert healed["acceptance"]["checks"][0]["expected_path"] == expected
    # 裸 /openapi.json（404）同时被规范化成带 apikey 的 docs 端点
    assert healed["acceptance"]["checks"][0]["actual_url"] == (
        "{base_url}/docs/openapi.json?apikey={env:DOCS_API_KEY}"
    )
    assert healed["revision"] == loaded["revision"] + 1

    # 落库生效 + 幂等：再自愈一次不再产生新 revision
    on_disk = store.get(task_id)
    assert on_disk["acceptance"]["checks"][0]["expected_path"] == expected
    again = worker._self_heal_placeholders(on_disk)
    assert again["revision"] == on_disk["revision"]

    # 校验通过（从磁盘重读，避免 store 返回对象里的内部 _commit 字段干扰校验）
    assert worker._validation_errors(store.get(task_id)) == []

    # 自愈事件留痕
    events = [load_json(p) for p in (work / "events" / task_id).glob("*.json")]
    assert any(e["type"] == "audit.correction_recorded" for e in events)


@pytest.mark.parametrize("fail_status", ["failed", "timed_out"])
def test_worker_stops_heartbeat_before_writing_codex_failure(tmp_path, monkeypatch, fail_status):
    """回归：codex 主动失败/超时写 failed 前必须先停心跳线程。

    否则心跳在 _fail 的 get→fail 之间改 revision，_fail 撞 revision_conflict
    重试 3 次后放弃，任务永久卡在 in_progress（见 01M7MBHTD out-of-credits 事故）。
    """
    import handoff.worker as worker_mod

    work, config, backend, store, task = build(tmp_path)
    codex = FakeCodex(status=fail_status, message="启动即失败")
    worker = make_worker(work, config, store, backend, codex=codex)

    order: list[str] = []
    real_stop = worker_mod._Heartbeat.stop

    def spy_stop(self):
        order.append("heartbeat.stop")
        return real_stop(self)

    real_fail = worker._fail

    def spy_fail(*args, **kwargs):
        order.append("write_failed")
        return real_fail(*args, **kwargs)

    monkeypatch.setattr(worker_mod._Heartbeat, "stop", spy_stop)
    monkeypatch.setattr(worker, "_fail", spy_fail)

    worker.run_once()

    current = store.get(task["id"])
    assert current["status"] == "failed"
    # 第一次 heartbeat.stop 必须早于第一次写失败状态
    assert "heartbeat.stop" in order and "write_failed" in order
    assert order.index("heartbeat.stop") < order.index("write_failed"), order


def test_store_outage_writes_retryable_failure(tmp_path):
    """交接仓远端不可达（StoreSyncError）不能把任务按死等人捞。

    2026-12-17 晚间交接仓远端闪断：一个 attempt 在交付阶段被一次
    "git fetch 失败" 判成 failed(workspace)，任务停在 failed 没有任何
    自动路径会再碰它。现在的行为：写 retryable=true 的失败，到点由
    自动循环重新入队。
    """
    from handoff.errors import StoreSyncError

    work, config, backend, store, task = build(tmp_path)
    real_sync = store.sync
    raised = {"once": False}

    def flaky_sync():
        current = store.peek(task["id"])
        if current["status"] == "in_progress" and not raised["once"]:
            # 模拟任务刚进入 in_progress 远端就断：sync 失败一次
            raised["once"] = True
            raise StoreSyncError("git fetch 失败", stderr="ssh: connect failed", returncode=255)
        return real_sync()

    store.sync = flaky_sync  # type: ignore[method-assign]
    worker = make_worker(work, config, store, backend)
    worker.run_once()

    current = store.get(task["id"])
    assert current["status"] == "failed"
    assert current["failure"]["stage"] == "workspace"
    assert current["failure"]["retryable"] is True, current["failure"]
    assert current["failure"]["retry_at"], current["failure"]
