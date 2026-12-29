"""Exercise retry accounting and lease races with a real Git task store."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from shutil import copytree

import pytest

from handoff import ids
from handoff.config import Config
from handoff.errors import ConflictError, LeaseError
from handoff.store import Actor, TaskStore
from handoff.timeutil import parse
from helpers import git, load_json, make_bare_remote, make_store_repo, make_task, repo_entry, write_config


def _stores(tmp_path):
    checkout, bare = make_store_repo(tmp_path)
    backend = make_bare_remote(tmp_path, "api", {"src/order.py": "x = 1"})
    write_config(checkout, repos=[repo_entry("org/api", "backend", backend), repo_entry("org/web", "frontend", backend)])
    config = Config.load(checkout)
    store = TaskStore(checkout, config)
    task = store.create(make_task(ids.task_id(), base_sha=git(backend, "rev-parse", "dev")))
    git(tmp_path, "clone", str(bare), "peer")
    peer = tmp_path / "peer"
    copytree(checkout / "config", peer / "config")
    return store, TaskStore(peer, Config.load(peer)), bare, task


@pytest.mark.parametrize("action", ["expire", "claim"])
def test_lease_renewal_that_wins_remote_cas_is_not_overwritten(tmp_path, monkeypatch, action):
    store, peer, bare, task = _stores(tmp_path)
    task_id = task["id"]
    clock = datetime.now(timezone.utc).replace(microsecond=0)
    monkeypatch.setattr("handoff.store.now", lambda: clock)
    claimed = store.claim(task_id, worker_id="w1", lease_seconds=1)
    clock += timedelta(seconds=2)
    assert not store.still_owner(task_id, worker_id="w1", attempt=1)
    renewed = []
    original = store._build_tree_commit

    def publish_peer_renewal(base, changes, message):
        candidate = original(base, changes, message)
        if not renewed:
            renewed.append(peer.renew_lease(task_id, worker_id="w1", attempt=1, lease_seconds=600))
        return candidate

    # A separate clone advances the remote after the losing candidate is built,
    # not merely before the lease check. A losing commit must not wedge sync.
    monkeypatch.setattr(store, "_build_tree_commit", publish_peer_renewal)
    with pytest.raises(ConflictError, match="revision"):
        if action == "expire":
            store.expire_lease(task_id)
        else:
            store.claim(task_id, worker_id="w2")
    assert renewed[0]["revision"] == claimed["revision"] + 1
    current = store.get(task_id)
    assert current["revision"] == renewed[0]["revision"]
    assert current["claim"] == renewed[0]["claim"]
    assert store.still_owner(task_id, worker_id="w1", attempt=1)
    assert git(store.root, "rev-parse", "HEAD") == git(bare, "rev-parse", "main")


def test_released_claim_can_never_renew_its_replacement(tmp_path):
    store, peer, _bare, task = _stores(tmp_path)
    task_id = task["id"]
    first = store.claim(task_id, worker_id="same-worker")
    peer.release_lease(task_id, actor=Actor("user", "review"), reason="restart")
    second = peer.claim(task_id, worker_id="same-worker")
    with pytest.raises(LeaseError):
        store.renew_lease(task_id, worker_id="same-worker", attempt=first["attempt"])
    assert store.get(task_id)["claim"] == second["claim"]


def test_automatic_retry_budget_survives_requeue_claim_and_restart(tmp_path, monkeypatch):
    from handoff.panel.service import PanelService
    from handoff.worker import Worker, WorkerOptions

    store, peer, _bare, task = _stores(tmp_path)
    task_id = task["id"]
    actor = Actor("worker", "w1")
    clock = datetime.now(timezone.utc).replace(microsecond=0)
    monkeypatch.setattr("handoff.panel.service.now", lambda: clock)
    # Only the scheduler's store and actor are needed; don't start background
    # panel polling threads that might race the explicit scheduler calls.
    service = object.__new__(PanelService)
    service._store = lambda *, push=True: TaskStore(store.root, store.config, push=push)
    service._require_backend = lambda _: None

    def claim_and_fail(expected_count):
        claimed = store.claim(task_id, worker_id="w1")
        assert claimed["failure"] is None
        staging = store.event_dir(task_id) / ".tmp-abandoned.json"
        staging.write_text(json.dumps({
            "task_id": task_id, "task_revision": claimed["revision"],
            "to_status": "open", "metadata": {"auto_retry_count": 99},
        }), encoding="utf-8")
        try:
            assert store.auto_retry_count(claimed) == expected_count
        finally:
            staging.unlink()
        store.transition(task_id, "in_progress", expected_revision=claimed["revision"], summary="test", actor=actor)
        worker = Worker.__new__(Worker)
        worker.store = store
        worker.options = WorkerOptions(worker_id="w1", auto_retry=True, max_auto_retries=2, retry_base_seconds=60)
        worker.log = lambda _: None
        worker._fail(task_id, "codex", "service busy", failure={"code": "SERVER"})
        failed = store.get(task_id)
        assert failed["status"] == "failed"
        assert failed["failure"]["retry_count"] == expected_count
        return failed

    first = claim_and_fail(0)
    assert first["failure"]["retryable"]
    clock = parse(first["failure"]["retry_at"]) - timedelta(seconds=1)
    assert service._requeue_due_retries() == []
    clock += timedelta(seconds=1)
    assert service._requeue_due_retries() == [task_id]
    assert service._requeue_due_retries() == []
    # Publish and verify an independent clone can recover the same count.
    store.sync()
    assert peer.auto_retry_count(peer.get(task_id)) == 1
    second = claim_and_fail(1)
    assert second["failure"]["retryable"]
    assert (parse(second["failure"]["retry_at"]) - parse(second["failure"]["at"])).total_seconds() == pytest.approx(120, abs=3)
    clock = parse(second["failure"]["retry_at"])
    assert service._requeue_due_retries() == [task_id]
    third = claim_and_fail(2)
    assert third["failure"]["retryable"] is False
    assert third["failure"]["retry_at"] is None
    assert service._requeue_due_retries() == []
    events = [load_json(path) for path in store.event_dir(task_id).glob("*.json") if not path.name.startswith(".")]
    assert sorted(e["metadata"]["auto_retry_count"] for e in events if "auto_retry_count" in e["metadata"]) == [1, 2]

    # A human who opts to retry an exhausted task gets a fresh budget.
    service.retry(task_id)
    fresh = claim_and_fail(0)
    assert fresh["failure"]["retryable"]
