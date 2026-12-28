"""Public Git blobs must keep their bytes on Windows; CRLF text must not be pushed."""

from __future__ import annotations

import hashlib
import subprocess

import pytest

from handoff.config import Config
from handoff.errors import GitError
from handoff.gitcmd import run
from handoff.store import TaskStore
from helpers import git, make_bare_remote, make_store_repo, repo_entry, write_config


def _build(tmp_path):
    work, bare = make_store_repo(tmp_path)
    backend = make_bare_remote(tmp_path, "api", {"README.md": "demo\n"})
    write_config(work, repos=[repo_entry("org/api", "backend", backend)])
    return TaskStore(work, Config.load(work), sync_wait_seconds=0), bare


def _raw_git(repo, *args: str) -> bytes:
    return subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, check=True,
        text=False,
    ).stdout


def _seed_legacy_text(store, rel: str, body: bytes, message: str = "legacy CRLF") -> str:
    """Create a commit like the old Windows writer, bypassing the new guard."""
    path = store.root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    git(store.root, "add", rel)
    git(store.root, "commit", "-m", message)
    return git(store.root, "rev-parse", "HEAD")


def test_git_bytes_input_bypasses_windows_newline_translation():
    data = b"first\nsecond\n"
    expected = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
    result = run(["git", "hash-object", "--stdin"], input_bytes=data)
    assert result.ok
    assert result.stdout.strip() == expected
    with pytest.raises(ValueError, match="mutually exclusive"):
        run(["git", "hash-object", "--stdin"], input_text="x", input_bytes=b"x")


def test_local_atomic_json_write_keeps_lf_bytes(tmp_path):
    store, _ = _build(tmp_path)
    path = store.tasks_dir / "probe.json"
    store._atomic_write(path, {"title": "中文", "nested": {"ok": True}})
    raw = path.read_bytes()
    assert b"\r\n" not in raw
    assert raw == '{\n  "title": "中文",\n  "nested": {\n    "ok": true\n  }\n}\n'.encode("utf-8")


def test_tree_transaction_publishes_exact_lf_utf8_bytes(tmp_path):
    store, bare = _build(tmp_path)
    rel = "conversations/probe.json"
    body = '{\n  "text": "中文",\n  "status": "queued"\n}\n'
    result, sha = store._tree_transaction(lambda _base: ({rel: body}, {"id": "probe"}, "LF probe"))
    assert result == {"id": "probe"}
    assert sha == git(bare, "rev-parse", "main")
    assert git(store.root, "rev-parse", "HEAD") == sha
    assert _raw_git(bare, "cat-file", "blob", f"{sha}:{rel}") == body.encode("utf-8")
    assert git(store.root, "status", "--porcelain", "-uno") == ""


def test_candidate_with_crlf_text_is_rejected_before_commit_or_push(tmp_path):
    store, bare = _build(tmp_path)
    base = git(bare, "rev-parse", "main")
    with pytest.raises(GitError, match="CRLF"):
        store._build_tree_commit(
            base, {"conversations/probe.json": '{\r\n  "status": "queued"\r\n}\r\n'}, "bad candidate",
        )
    assert git(bare, "rev-parse", "main") == base
    assert git(store.root, "rev-parse", "HEAD") == base
    assert git(store.root, "status", "--porcelain", "-uno") == ""


def test_guard_only_checks_add_and_modified_text(tmp_path):
    store, bare = _build(tmp_path)
    legacy = "contracts/legacy.txt"
    _seed_legacy_text(store, legacy, b"old\r\nvalues\r\n")
    # Model history that predates the new publisher guard.
    git(store.root, "push", "origin", "HEAD:main")
    base = git(bare, "rev-parse", "main")

    # Existing CRLF outside the diff must not block unrelated LF protocol writes.
    result, sha = store._tree_transaction(
        lambda _base: ({"tasks/probe.json": '{"ok": true}\n'}, {"ok": True}, "unrelated LF write"),
    )
    assert result == {"ok": True}
    assert git(bare, "rev-parse", "main") == sha
    assert git(store.root, "status", "--porcelain", "-uno") == ""

    # Editing a legacy text blob still carrying CRLF is not publishable.
    before = git(bare, "rev-parse", "main")
    with pytest.raises(GitError, match="CRLF"):
        store._build_tree_commit(before, {legacy: "old\r\nchanged\r\n"}, "still CRLF")
    assert git(bare, "rev-parse", "main") == before

    # Deleting that legacy blob is allowed.
    _, deleted = store._tree_transaction(lambda _base: ({legacy: None}, {"deleted": True}, "remove legacy"))
    assert deleted == git(bare, "rev-parse", "main")
    assert legacy.encode() not in _raw_git(bare, "ls-tree", "-r", "--name-only", "main", "--", "contracts")
    assert base != deleted


def test_binary_attachments_with_crlf_and_nul_remain_publishable(tmp_path):
    store, bare = _build(tmp_path)
    rel = "artifacts/fixture.bin"
    payload = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\r\n\x00binary\r\n"
    path = store.root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    sha = store._commit("binary attachment")
    assert sha
    store._push()
    assert git(bare, "rev-parse", "main") == sha
    assert git(store.root, "status", "--porcelain", "-uno") == ""
    assert _raw_git(bare, "cat-file", "blob", f"{sha}:{rel}") == payload


def test_sync_refuses_to_push_a_pending_legacy_crlf_commit(tmp_path):
    store, bare = _build(tmp_path)
    remote_before = git(bare, "rev-parse", "main")
    local = _seed_legacy_text(store, "contracts/pending.txt", b"draft\r\nbody\r\n")
    with pytest.raises(GitError, match="CRLF"):
        store.sync()
    assert git(bare, "rev-parse", "main") == remote_before
    assert git(store.root, "rev-parse", "HEAD") == local
    assert git(store.root, "status", "--porcelain", "-uno") == ""
