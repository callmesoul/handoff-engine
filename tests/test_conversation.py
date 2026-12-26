"""Conversation mutations use the shared Git head, not task revisions or local files."""
from datetime import datetime, timedelta, timezone

import pytest

from handoff import ids
from handoff.config import Config
from handoff.conversation import MAX_TEXT_BYTES, ConversationStore, change_eligible, public_message
from handoff.errors import ConflictError, LeaseError, SchemaError, StoreSyncError, TaskNotFound
from handoff.gitcmd import Result
from handoff.store import CLI, TaskStore
from helpers import git, make_bare_remote, make_store_repo, make_task, repo_entry, write_config


@pytest.fixture
def setup(tmp_path):
    work, bare = make_store_repo(tmp_path)
    backend = make_bare_remote(tmp_path, "api", {"README.md": "test\n"})
    repos = [repo_entry("org/api", "backend", backend), repo_entry("org/web", "frontend", backend)]
    write_config(work, repos=repos)
    store = TaskStore(work, Config.load(work), sync_wait_seconds=0)
    task = store.create(make_task(ids.task_id(), base_sha=git(backend, "rev-parse", "dev")))

    def clone(name="peer", **kwargs):
        peer = tmp_path / name
        git(tmp_path, "clone", str(bare), str(peer))
        git(peer, "config", "user.email", "peer@example.invalid")
        git(peer, "config", "user.name", "test peer")
        write_config(peer, repos=repos)
        return TaskStore(peer, Config.load(peer), sync_wait_seconds=0, **kwargs)

    return store, bare, task, clone


def _submit(conversation, task_id, request_id="req-1", text="What does 状态 mean?"):
    return conversation.submit(task_id, request_id=request_id, kind="question", text=text)


def _race_candidate_once(monkeypatch, store, action):
    original = store._build_tree_commit
    raced = []

    def build(*args):
        sha = original(*args)
        if not raced:
            raced.append(action())
        return sha

    monkeypatch.setattr(store, "_build_tree_commit", build)
    return raced


def test_submit_redacts_preserves_task_and_is_idempotent_across_clones(setup):
    store, bare, task, clone = setup
    task_id = task["id"]
    conversation = ConversationStore(store)
    secret = "mySecret1234"
    raw = f"service token={secret}：为什么失败？\0"
    before_events = git(bare, "ls-tree", "-r", "main", "events")

    message = _submit(conversation, task_id, text=raw)
    after = git(bare, "rev-parse", "main")
    remote = ConversationStore(clone())
    assert remote.list(task_id) == [message]
    assert _submit(remote, task_id, text=raw) == message
    assert git(bare, "rev-parse", "main") == after
    assert message["text"] == "service token=[redacted]"
    assert message["submitted_attempt"] == 0
    assert message["attempt"] is None
    assert message["status"] == "queued"
    assert store.get(task_id) == {k: v for k, v in task.items() if k != "_commit"}
    assert git(bare, "ls-tree", "-r", "main", "events") == before_events
    assert git(bare, "diff-tree", "--no-commit-id", "--name-only", "-r", "main") == f"conversations/{task_id}.json"
    assert secret not in git(bare, "show", f"main:conversations/{task_id}.json")
    with pytest.raises(ConflictError):
        _submit(remote, task_id, text=raw.replace(secret, "otherSecret1234"))
    with pytest.raises(ConflictError):
        remote.submit(task_id, request_id="req-1", kind="change", text=raw)
    assert "request_digest" not in message


@pytest.mark.parametrize("request_id,kind,text", [
    ("../req", "question", "yes"), ("a" * 129, "question", "yes"), ("sk-" + "a" * 16, "question", "yes"),
    ("req", "admin", "yes"), ("req", [], "yes"), ("req", "question", 1), ("req", "question", "\x01  "),
    ("req", "question", "\ud800"), ("req", "question", "中" * (MAX_TEXT_BYTES // 3 + 1)),
])
def test_invalid_submissions_do_not_write(setup, request_id, kind, text):
    store, bare, task, _ = setup
    head = git(bare, "rev-parse", "main")
    with pytest.raises(SchemaError):
        ConversationStore(store).submit(task["id"], request_id=request_id, kind=kind, text=text)
    assert git(bare, "rev-parse", "main") == head


def test_cancelled_task_rejects_new_request_and_can_block_pending(setup):
    store, _, task, _ = setup
    task_id = task["id"]
    queue = ConversationStore(store)
    queued = _submit(queue, task_id)
    store.transition(task_id, "cancelled", expected_revision=task["revision"], summary="cancelled")
    with pytest.raises(SchemaError, match="取消"):
        _submit(queue, task_id, request_id="new")
    with pytest.raises(SchemaError, match="取消"):
        queue.claim(task_id, message_id=queued["id"], worker_id="worker", session_id="session")
    blocked = queue.claim(task_id, message_id=queued["id"], worker_id="worker", session_id=None)
    assert queue.finish(
        task_id, message_id=queued["id"], worker_id="worker", claim_id=blocked["claim_id"],
        state="blocked", reply="The task was cancelled.",
    )["status"] == "blocked"


def test_fifo_expiry_heartbeat_fencing_and_replay(setup):
    store, _, task, clone = setup
    task_id = task["id"]
    at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    clock = lambda: at
    first = ConversationStore(store, clock=clock)
    queued = _submit(first, task_id)
    next_message = _submit(first, task_id, request_id="req-2")
    same = {"message_id": queued["id"], "worker_id": "worker"}
    next_args = {**same, "message_id": next_message["id"]}
    assert first.ready() == [queued]
    assert first.claim(task_id, session_id="session", **next_args) is None

    # The attempt at receipt is historical; claim binds the then-current attempt.
    store.claim(task_id, worker_id="delivery-worker")
    assert first.claim(task_id, session_id="session", attempt=0, **same) is None
    assert first.claim(task_id, session_id="session", allowed_task_states={"open"}, **same) is None
    claimed = first.claim(
        task_id, session_id="session", attempt=1, lease_seconds=10, allowed_task_states={"claimed"}, **same,
    )
    assert claimed["status"] == "running"
    assert (claimed["submitted_attempt"], claimed["attempt"]) == (0, 1)
    assert first.ready() == []

    old = {**same, "claim_id": claimed["claim_id"]}
    at += timedelta(seconds=9)
    assert first.heartbeat(task_id, lease_seconds=10, **old)["lease_expires_at"].startswith("2026-01-01T00:00:19")
    at += timedelta(seconds=10)
    with pytest.raises(LeaseError):
        first.finish(task_id, state="replied", reply="stale", **old)
    with pytest.raises(LeaseError):
        first.heartbeat(task_id, **old)

    # Simulate process restart and a newer active delivery attempt. The same
    # worker name does not accidentally fence out its replacement or revive an old claim.
    store.release_lease(task_id, reason="retry", actor=CLI)
    store.claim(task_id, worker_id="delivery-worker")
    restarted = ConversationStore(clone(), clock=clock)
    assert restarted.ready() == [first.list(task_id)[0]]
    assert restarted.claim(task_id, session_id="other-session", **same) is None
    assert restarted.claim(task_id, session_id="session", attempt=2, **same) is None
    reclaimed = restarted.claim(task_id, session_id="session", attempt=1, **same)
    assert (reclaimed["id"], reclaimed["session_id"], reclaimed["attempt"]) == (queued["id"], "session", 1)
    assert reclaimed["claim_id"] != old["claim_id"]
    assert not first.still_owner(task_id, **old)
    with pytest.raises(LeaseError):
        first.finish(task_id, state="replied", reply="stale", **old)

    new = {**same, "claim_id": reclaimed["claim_id"]}
    assert restarted.still_owner(task_id, **new)
    args = {**new, "state": "replied", "reply": "token=abcdefghi", "delivery": {"summary": ["token=abcdefghi"]}}
    replied = restarted.finish(task_id, **args)
    assert replied == restarted.finish(task_id, **args)
    with pytest.raises(ConflictError):
        restarted.finish(task_id, **{**args, "reply": "modified"})
    assert replied["reply"] == "token=[redacted]"
    assert replied["delivery"] == {"summary": ["token=[redacted]"]}
    assert restarted.terminal(sync=False) == [replied]
    assert restarted.commit_for(task_id) == git(restarted.store.root, "rev-parse", "origin/main")
    assert first.ready() == [next_message]
    assert first.task_snapshot(task_id)["attempt"] == 2
    assert set(public_message(replied)).isdisjoint({"worker_id", "session_id", "claim_id", "lease_expires_at", "delivery"})

    missing_session = first.claim(task_id, session_id=None, **next_args)
    finish_args = {**next_args, "claim_id": missing_session["claim_id"], "reply": "Session missing."}
    with pytest.raises(SchemaError):
        first.finish(task_id, state="replied", **finish_args)
    assert first.finish(task_id, state="blocked", **finish_args)["status"] == "blocked"
    assert not first.ready()


def test_same_request_race_is_idempotent_and_concurrent_appends_are_ordered(setup, monkeypatch):
    store, bare, task, clone = setup
    task_id = task["id"]
    first, peer = ConversationStore(store), ConversationStore(clone())
    raced = _race_candidate_once(monkeypatch, store, lambda: _submit(peer, task_id))
    assert _submit(first, task_id) == raced[0]
    assert len(first.list(task_id)) == 1
    assert git(store.root, "rev-parse", "HEAD") == git(bare, "rev-parse", "main")

    monkeypatch.undo()
    raced = _race_candidate_once(monkeypatch, store, lambda: _submit(peer, task_id, "peer-req"))
    later = _submit(first, task_id, "first-req")
    assert first.list(task_id) == [peer.list(task_id)[0], raced[0], later]
    assert git(store.root, "status", "--porcelain", "-uno") == ""


def test_one_claim_wins_after_real_non_fast_forward(setup, monkeypatch):
    store, _, task, clone = setup
    task_id = task["id"]
    first, peer = ConversationStore(store), ConversationStore(clone())
    queued = _submit(first, task_id)
    message = {"message_id": queued["id"], "session_id": "same-session"}
    raced = _race_candidate_once(monkeypatch, store, lambda: peer.claim(task_id, worker_id="peer", **message))
    assert first.claim(task_id, worker_id="first", **message) is None
    assert first.list(task_id) == raced
    assert first.still_owner(task_id, message_id=queued["id"], worker_id="peer", claim_id=raced[0]["claim_id"])


@pytest.mark.parametrize("delete_first", [False, True])
def test_deletion_racing_first_submission_never_leaves_an_orphan(setup, monkeypatch, delete_first):
    store, bare, task, clone = setup
    task_id = task["id"]
    first, peer_store = ConversationStore(store), clone()
    peer = ConversationStore(peer_store)
    if delete_first:
        raced = _race_candidate_once(monkeypatch, store, lambda: peer_store.delete_tasks([task_id]))
        with pytest.raises(TaskNotFound):
            _submit(first, task_id)
        assert raced[0]["deleted"] == [task_id]
    else:
        raced = _race_candidate_once(monkeypatch, store, lambda: _submit(peer, task_id))
        deletion = store.delete_tasks([task_id])
        assert raced[0]["status"] == "queued"
        assert deletion["deleted"] == [task_id]
    assert not git(bare, "ls-tree", "-r", "main", "conversations")
    assert git(store.root, "status", "--porcelain", "-uno") == ""
    assert first.terminal() == []
    with pytest.raises(TaskNotFound):
        peer.list(task_id)


def test_lost_push_ack_is_safe_to_retry_in_new_clone(setup, monkeypatch):
    import handoff.store as store_module

    store, bare, task, clone = setup
    task_id = task["id"]
    original = store_module.git

    def lose_ack(root, *args, **kwargs):
        result = original(root, *args, **kwargs)
        if root == store.root and args[:2] == ("push", "--porcelain") and result.ok:
            return Result(result.argv, 1, "", "connection lost after publish")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(store_module, "git", lose_ack)
        with pytest.raises(StoreSyncError):
            _submit(ConversationStore(store), task_id)
    published = git(bare, "rev-parse", "main")
    restarted = ConversationStore(clone("restarted"))
    assert _submit(restarted, task_id) == restarted.list(task_id)[0]
    assert git(bare, "rev-parse", "main") == published
    assert len(ConversationStore(store).list(task_id)) == 1


def test_reads_committed_snapshot_without_touching_dirty_checkout(setup):
    store, bare, task, clone = setup
    task_id = task["id"]
    peer = clone(allow_dirty=True)
    local_notes = peer.root / ".gitignore"
    local_notes.write_text(".handoff-run/\n# keep edits\n", encoding="utf-8")
    git(peer.root, "add", ".gitignore")
    committed = _submit(ConversationStore(peer), task_id)
    assert ConversationStore(store).list(task_id) == [committed]
    assert "# keep edits" in local_notes.read_text(encoding="utf-8")
    assert git(peer.root, "diff", "--cached", "--name-only") == ".gitignore"
    assert "# keep edits" not in git(bare, "show", "main:.gitignore")



def test_corrupt_snapshot_does_not_block_other_tasks_in_sweep(setup, caplog):
    store, _, first, _ = setup
    second = store.create(make_task(ids.task_id(), base_sha=first["target"]["base_sha"]))
    conversation = ConversationStore(store)
    first_msg = _submit(conversation, first["id"])
    second_msg = _submit(conversation, second["id"])

    # Manual corruption is not reinterpreted as an empty queue or overwritten.
    path = store._conversation_path(first["id"])
    (store.root / path).write_text("{}\n", encoding="utf-8")
    git(store.root, "add", path)
    git(store.root, "commit", "-m", "simulate malformed snapshot")
    git(store.root, "push", "origin", "main")
    assert conversation.ready() == [second_msg]
    assert not conversation.terminal(sync=False)
    assert first["id"] in caplog.text
    assert first_msg["id"] not in caplog.text
    with pytest.raises(SchemaError):
        conversation.list(first["id"], sync=False)
    with pytest.raises(SchemaError):
        _submit(conversation, first["id"], request_id="never-replaces")


def test_no_sync_reads_only_use_the_cached_git_ref(setup, monkeypatch):
    store, _, task, clone = setup
    writer = ConversationStore(store)
    cloned = clone()
    reader = ConversationStore(cloned)
    msg = _submit(writer, task["id"])

    def never_sync():
        raise AssertionError("read unexpectedly synchronized")

    with monkeypatch.context() as patch:
        patch.setattr(cloned, "sync", never_sync)
        assert reader.list(task["id"], sync=False) == []
        assert reader.ready(sync=False) == []
        assert reader.terminal(sync=False) == []
        assert reader.commit_for(task["id"]) == ""
    assert reader.list(task["id"]) == [msg]
    assert reader.ready(sync=False) == [msg]



def _change(conversation, task_id, request_id="change-req"):
    return conversation.submit(task_id, request_id=request_id, kind="change", text="Change the status label")


def _approve(conversation, parent, message, **overrides):
    return conversation.approve_change(**{
        "task_id": parent["id"], "message_id": message["id"], "worker_id": "worker",
        "session_id": "known-session", "parent_attempt": parent["attempt"], **overrides,
    })


def test_change_approval_is_atomic_and_only_fenced_child_can_start(setup, monkeypatch):
    store, bare, task, clone = setup
    task_id = task["id"]
    parent = store.fail(task_id, stage="codex", message="Stopped")
    first, peer_store = ConversationStore(store), clone()
    peer = ConversationStore(peer_store)
    change = _change(first, task_id)
    assert change_eligible(parent, change)
    assert first.claim(task_id, message_id=change["id"], worker_id="worker", session_id="known-session") is None
    raced = _race_candidate_once(monkeypatch, store, lambda: _approve(peer, parent, change))
    assert _approve(first, parent, change) is None
    approved = raced[0]
    child_id = f"ho-{task_id[3:11]}-{change['id']}"
    assert approved["delivery"] == {"task_id": child_id}
    assert public_message(approved)["delivery"] == {"task_id": child_id}
    landed = git(bare, "diff-tree", "--no-commit-id", "--name-only", "-r", "main").splitlines()
    assert f"tasks/{child_id}.json" in landed and f"conversations/{task_id}.json" in landed
    assert len(landed) == 3 and any(path.startswith(f"events/{child_id}/") for path in landed)
    assert first.task_snapshot(task_id) == {k: v for k, v in parent.items() if not k.startswith("_")}
    child = first.task_snapshot(child_id)
    assert (child["revision"], child["status"], child["attempt"]) == (1, "open", 0)
    assert child["conversation_origin"] == {"task_id": task_id, "message_id": change["id"]}
    assert child["scope"] == parent["scope"] and child["acceptance"] == {"environment": "dev", "checks": []}
    assert "base_sha" not in child["target"]
    assert not child["result"]["head_sha"] and not child["deployment"]["observed_sha"]

    sha = parent["target"]["base_sha"]
    with pytest.raises(LeaseError):
        store.claim(child_id, worker_id="worker", base_sha=sha)
    with pytest.raises(LeaseError):
        store.claim(child_id, worker_id="stranger", base_sha=sha, conversation_claim_id=approved["claim_id"])
    with pytest.raises(LeaseError):
        store.claim(task_id, worker_id="worker", base_sha=sha)
    with pytest.raises(LeaseError):
        store.transition(task_id, "open", expected_revision=parent["revision"], summary="retry")
    claimed = store.claim(child_id, worker_id="worker", base_sha=sha, conversation_claim_id=approved["claim_id"])
    assert (claimed["status"], claimed["attempt"], claimed["revision"]) == ("claimed", 1, 2)
    assert claimed["scope"] == parent["scope"]
    with pytest.raises(LeaseError):
        peer_store.claim(child_id, worker_id="worker", base_sha=sha, conversation_claim_id=approved["claim_id"])

    # The parent is untouched and can be restarted once the reservation is terminal.
    closed = first.finish(
        task_id, message_id=change["id"], worker_id="worker", claim_id=approved["claim_id"],
        state="blocked", reply="Needs intervention.",
    )
    assert closed["delivery"] == {"task_id": child_id}
    assert store.transition(task_id, "open", expected_revision=parent["revision"], summary="retry")["status"] == "open"


def test_expired_change_approval_is_reconciliation_only(setup):
    store, bare, task, clone = setup
    task_id = task["id"]
    parent = store.fail(task_id, stage="codex", message="Stopped")
    at = datetime.now(timezone.utc)
    clock = lambda: at
    first = ConversationStore(store, clock=clock)
    change = _change(first, task_id)
    approved = _approve(first, parent, change, lease_seconds=5)
    child_id = approved["delivery"]["task_id"]
    at += timedelta(seconds=6)
    restarted = ConversationStore(clone(), clock=clock)
    assert not _approve(restarted, parent, change, session_id="different")
    recovered = _approve(restarted, parent, change)
    assert recovered["id"] == approved["id"] and recovered["delivery"] == approved["delivery"]
    assert recovered["claim_id"] != approved["claim_id"] and recovered["recovery_only"] is True
    assert git(bare, "diff-tree", "--no-commit-id", "--name-only", "-r", "main") == f"conversations/{task_id}.json"
    with pytest.raises(LeaseError):
        restarted.claim_delivery_task(
            child_id, worker_id="worker", claim_id=recovered["claim_id"],
            lease_seconds=600, base_sha=parent["target"]["base_sha"],
        )
    assert restarted.task_snapshot(child_id)["revision"] == 1
    with pytest.raises(LeaseError):
        restarted.finish(
            task_id, message_id=change["id"], worker_id="worker", claim_id=approved["claim_id"],
            state="blocked", reply="Old owner",
        )


def test_out_of_order_rejection_does_not_jump_fifo(setup):
    store, _, task, _ = setup
    task_id = task["id"]
    parent = store.fail(task_id, stage="codex", message="Stopped")
    queue = ConversationStore(store)
    earlier = _submit(queue, task_id)
    change = _change(queue, task_id)
    assert _approve(queue, parent, change) is None
    rejected = queue.reject_change(task_id, message_id=change["id"], worker_id="worker")
    assert rejected == queue.reject_change(task_id, message_id=change["id"], worker_id="worker")
    assert rejected["status"] == "blocked" and rejected["session_id"] is None
    assert rejected["delivery"] is None and queue.ready() == [earlier]
    assert queue.terminal(sync=False) == [rejected]


def test_change_rejects_unsafe_or_superseded_parent(setup):
    store, _, task, _ = setup
    task_id = task["id"]
    parent = store.fail(task_id, stage="codex", message="Stopped")
    queue = ConversationStore(store)
    change = _change(queue, task_id)
    assert _approve(queue, parent, change, parent_attempt=1) is None
    parent = store.update(
        task_id, expected_revision=parent["revision"],
        mutate=lambda row: row["migration"].update(required=True, plan="manual operation"),
        event_type="audit.correction_recorded", summary="Migration required",
    )
    assert not change_eligible(parent, change)
    with pytest.raises(SchemaError, match="迁移"):
        _approve(queue, parent, change)
    assert queue.ready() == [change]
    assert {row["id"] for row in store.list_tasks()} == {task_id}



def test_change_success_requires_real_committed_delivery_and_exact_receipt(setup):
    store, _, task, _ = setup
    task_id = task["id"]
    parent = store.fail(task_id, stage="codex", message="Stopped")
    queue = ConversationStore(store)
    change = _change(queue, task_id)
    approved = _approve(queue, parent, change)
    child_id = approved["delivery"]["task_id"]
    finish = {
        "task_id": task_id, "message_id": change["id"], "worker_id": "worker",
        "claim_id": approved["claim_id"], "state": "replied", "reply": "Delivered.",
    }
    sha = parent["target"]["base_sha"]
    receipt = {"task_id": child_id, "status": "delivered", "head_sha": sha, "pr_url": None}
    with pytest.raises(SchemaError, match="已交付"):
        queue.finish(**finish)
    with pytest.raises(SchemaError, match="不符"):
        queue.finish(**finish, delivery=receipt)
    with pytest.raises(SchemaError, match="不能作为"):
        _change(queue, child_id)
    with pytest.raises(SchemaError, match="不能作为"):
        queue.reject_change(child_id, message_id=change["id"], worker_id="worker")
    with pytest.raises(SchemaError, match="不能作为"):
        queue.approve_change(
            child_id, message_id=change["id"], worker_id="worker", session_id="known-session", parent_attempt=0,
        )

    claimed = store.claim(child_id, worker_id="worker", base_sha=sha, conversation_claim_id=approved["claim_id"])
    involved = store.transition(child_id, "in_progress", expected_revision=claimed["revision"], summary="Started")
    store.transition(
        child_id, "delivered", expected_revision=involved["revision"], summary="Delivered",
        mutate=lambda row: row["result"].update(branch="handoff/test", head_sha=sha),
    )
    with pytest.raises(SchemaError, match="不符"):
        queue.finish(**finish, delivery={**receipt, "head_sha": "f" * 40})
    with pytest.raises(SchemaError, match="HTTPS"):
        queue.finish(**finish, delivery={**receipt, "pr_url": "https://user:password@code.invalid/pr/1"})
    with pytest.raises(SchemaError, match="不匹配"):
        queue.finish(**finish, delivery={**receipt, "worktree": "/home/user/project"})
    success = queue.finish(**finish, delivery=receipt)
    assert queue.finish(**finish, delivery=receipt) == success
    assert queue.terminal() == [success]
    assert public_message(success)["delivery"] == receipt
    assert not queue.ready()


@pytest.mark.parametrize("use_reopen", [False, True])
def test_approval_wins_same_git_cas_against_parent_restart(setup, monkeypatch, use_reopen):
    store, _, task, clone = setup
    task_id = task["id"]
    parent = store.fail(task_id, stage="codex", message="Stopped")
    first, peer = ConversationStore(store), ConversationStore(clone())
    change = _change(first, task_id)
    raced = _race_candidate_once(monkeypatch, store, lambda: _approve(peer, parent, change))
    with pytest.raises(LeaseError):
        if use_reopen:
            store.transition(task_id, "open", expected_revision=parent["revision"], summary="retry")
        else:
            store.claim(task_id, worker_id="other")
    assert first.list(task_id) == raced
    assert first.task_snapshot(task_id)["status"] == "failed"
