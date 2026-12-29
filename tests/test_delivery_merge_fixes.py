"""Regression coverage using temporary Git repositories and a fake host."""
from dataclasses import replace

import pytest

from handoff import ids
from handoff.errors import ConfigError, ExecutionError, GitError
from handoff.git_host import MergeRejected
from handoff.merge_serial import read_pending
from handoff.workspace import Workspace
from handoff.worker import Worker, WorkerOptions
from helpers import FakeCodex, git, make_task
from test_worker import _awaiting_merge, _events, build, make_worker


def _direct_worker(tmp_path, files):
    root, config, origin, store, task = build(tmp_path)
    direct = tmp_path / "my-repo"
    git(tmp_path, "clone", "-b", "dev", str(origin), str(direct))
    runner = FakeCodex(files)
    worker = Worker(root, config, WorkerOptions(worker_id="w1", workdir=str(direct), auto_commit=True),
                    store=store, codex=runner, logger=lambda _: None)
    return origin, store, task, direct, runner, worker


@pytest.mark.parametrize("dirty", ["unstaged", "staged", "untracked"])
def test_direct_auto_commit_rejects_preexisting_edits_before_running(tmp_path, dirty):
    origin, store, task, direct, runner, worker = _direct_worker(tmp_path, {"src/orders/Status.java": "new\n"})
    base = git(direct, "rev-parse", "HEAD")
    path = "src/orders/New.java" if dirty == "untracked" else "src/orders/Order.java"
    (direct / path).write_text("prior user work\n", encoding="utf-8")
    if dirty == "staged":
        git(direct, "add", "--", path)
    before = git(direct, "status", "--porcelain")

    worker.run_once()

    current = store.get(task["id"])
    assert current["status"] == "failed"
    assert "干净的工作区" in current["failure"]["message"]
    assert not (direct / "src/orders/Status.java").exists()
    assert (direct / path).read_text(encoding="utf-8") == "prior user work\n"
    assert git(direct, "status", "--porcelain") == before
    assert git(direct, "rev-parse", "HEAD") == git(origin, "rev-parse", "dev") == base


def test_direct_auto_push_never_publishes_preexisting_local_commit(tmp_path):
    origin, store, task, direct, runner, worker = _direct_worker(tmp_path, {"src/orders/Status.java": "task work\n"})
    remote_base = git(origin, "rev-parse", "dev")
    (direct / "README.md").write_text("Local work not ready to publish\n", encoding="utf-8")
    git(direct, "add", "README.md")
    git(direct, "commit", "-m", "local only")
    local_base = git(direct, "rev-parse", "HEAD")

    worker.run_once()

    current = store.get(task["id"])
    assert current["status"] == "delivered"
    assert "不会推送本地已有或未对齐的改动" in current["result"]["notes"]
    assert git(direct, "rev-parse", "HEAD^") == local_base
    assert git(origin, "rev-parse", "dev") == remote_base


def test_direct_auto_commit_rejects_unreported_worktree_changes(tmp_path):
    origin, store, task, direct, runner, worker = _direct_worker(tmp_path, {"src/orders/Status.java": "new\n"})
    run = runner.run

    def run_and_leave_other_edit(*args, **kwargs):
        out = run(*args, **kwargs)
        (direct / "src/orders/Order.java").write_text("unrelated concurrent edit\n", encoding="utf-8")
        return out

    runner.run = run_and_leave_other_edit
    base = git(direct, "rev-parse", "HEAD")
    worker.run_once()
    current = store.get(task["id"])
    assert current["status"] == "failed"
    assert "执行器未报告" in current["failure"]["message"]
    assert git(direct, "rev-parse", "HEAD") == git(origin, "rev-parse", "dev") == base


def test_path_only_commit_keeps_unrelated_index_contents(tmp_path):
    origin, store, task, direct, runner, worker = _direct_worker(tmp_path, {})
    repo = worker.config.repo("org/api")
    base = git(direct, "rev-parse", "HEAD")
    workspace = Workspace(repo, worker.root, task["id"], 1, direct=direct)
    workspace.prepare(base)
    workspace.prepare_direct_commit()
    (direct / "README.md").write_text("Unrelated staged edit\n", encoding="utf-8")
    git(direct, "add", "README.md")
    (direct / "src/orders/file[1].java").write_text("actual task edit\n", encoding="utf-8")
    (direct / "src/orders/file1.java").write_text("not selected\n", encoding="utf-8")

    sha = workspace.stage_paths_and_commit(["src/orders/file[1].java"], "task only")

    assert git(direct, "show", "--format=", "--name-only", sha) == "src/orders/file[1].java"
    assert git(direct, "diff", "--cached", "--name-only") == "README.md"
    assert git(direct, "status", "--porcelain").endswith("?? src/orders/file1.java")


def test_path_only_commit_failure_restores_intent_to_add_without_touching_index(tmp_path, monkeypatch):
    from handoff import workspace as workspace_module

    _, _, task, direct, _, worker = _direct_worker(tmp_path, {})
    base = git(direct, "rev-parse", "HEAD")
    workspace = Workspace(worker.config.repo("org/api"), worker.root, task["id"], 1, direct=direct)
    workspace.prepare(base)
    workspace.prepare_direct_commit()
    (direct / "README.md").write_text("Unrelated staged edit\n", encoding="utf-8")
    git(direct, "add", "README.md")
    new = "src/orders/Status.java"
    (direct / new).write_text("actual task edit\n", encoding="utf-8")
    original_git = workspace_module.git

    def fail_commit(path, *args, **kwargs):
        if len(args) > 1 and args[:2] == ("--literal-pathspecs", "commit"):
            raise GitError("rejected by local commit setup")
        return original_git(path, *args, **kwargs)

    monkeypatch.setattr(workspace_module, "git", fail_commit)
    before = git(direct, "status", "--porcelain")
    with pytest.raises(GitError, match="rejected by local commit setup"):
        workspace.stage_paths_and_commit([new], "task only")
    assert git(direct, "status", "--porcelain") == before
    assert git(direct, "diff", "--cached", "--name-only") == "README.md"


@pytest.mark.parametrize("value", ["false", "true", 0, 1, None])
def test_high_risk_merge_requires_a_yaml_boolean(tmp_path, value):
    with pytest.raises(ConfigError, match="allow_high_risk_auto_merge.*布尔值"):
        build(tmp_path, checks={"gate": {"allow_high_risk_auto_merge": value}})


@pytest.mark.parametrize("gate_passes", [True, False])
def test_high_risk_override_is_audited_even_if_another_gate_blocks(tmp_path, gate_passes):
    work, config, backend, store, task, host = _awaiting_merge(tmp_path)
    config.checks = replace(config.checks, gate=replace(
        config.checks.gate, allow_high_risk_auto_merge=True,
        high_risk_paths=("src/**",), required_checks=() if gate_passes else ("not present",),
    ))
    host.should_merge = True
    worker = make_worker(work, config, store, backend, host=host, auto_merge=True)
    worker._try_auto_merge(task["id"], config.repo("org/api"))
    events = [e for e in _events(work, task["id"]) if e["type"] == "pr.checks_updated"]
    assert len(events) == 1
    audit = events[0]["metadata"]
    assert audit["pr_number"] == 1
    assert audit["high_risk_override"] is True
    assert audit["gate_passed"] is gate_passes
    assert "src/orders/Status.java" in audit["high_risk_hits"]
    assert "src/**" in audit["high_risk_hits"]
    assert host.auto_merge_calls == ([1] if gate_passes else [])


def test_identical_blocked_gate_is_deduped_across_worker_instances(tmp_path):
    work, config, backend, store, task, host = _awaiting_merge(tmp_path)
    config.checks = replace(config.checks, gate=replace(
        config.checks.gate, required_checks=("not present",),
    ))
    for _ in range(2):
        worker = make_worker(work, config, store, backend, host=host, auto_merge=True)
        worker._try_auto_merge(task["id"], config.repo("org/api"))
    events = [e for e in _events(work, task["id"]) if e["type"] == "merge.blocked"]
    assert len(events) == 1
    assert store.get(task["id"])["revision"] == task["revision"]


@pytest.mark.parametrize("definite", [True, False])
def test_only_platform_confirmed_rejection_releases_merge_queue(tmp_path, definite, monkeypatch):
    work, config, backend, store, first, host = _awaiting_merge(tmp_path)
    second = make_task(ids.task_id(), base_sha=git(backend, "rev-parse", "dev"))
    store.create(second)
    make_worker(work, config, store, backend, host=host).run_once()
    real_merge = host.enable_auto_merge
    calls = []

    def merge(repo, number, *, method):
        calls.append(number)
        if number == 1:
            if definite:
                raise MergeRejected("base branch policy prohibits the merge")
            raise ExecutionError("connection reset by peer")
        return real_merge(repo, number, method=method)

    monkeypatch.setattr(host, "enable_auto_merge", merge)
    worker = make_worker(work, config, store, backend, host=host, auto_merge=True, merge_timeout=0)
    repo = config.repo("org/api")
    worker._try_auto_merge(first["id"], repo)
    assert bool(read_pending(work)) is (not definite)
    worker._try_auto_merge(second["id"], repo)
    assert calls == ([1, 2] if definite else [1])
    if not definite:
        worker._try_auto_merge(first["id"], repo)
        assert calls == [1], "an unacknowledged dispatch must not be sent again"
        assert read_pending(work)["pr_number"] == 1
