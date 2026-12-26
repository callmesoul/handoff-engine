"""短任务 ID：生成、新旧格式兼容校验，以及撞号重试。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from handoff import ids, notification, schema
from handoff import store as store_module
from handoff.commit_message import compose, fallback, normalize, strip_task_ids
from handoff.config import Config
from handoff.errors import ConflictError, GitError, SchemaError
from handoff.store import Actor, TaskStore
from helpers import git, make_bare_remote, make_store_repo, make_task, repo_entry, write_config

NEW_ID = "ho-20261226-00000001"
OTHER_ID = "ho-20261226-0000000A"
FRESH_ID = "ho-20261226-0000000B"
LEGACY_ID = "ho-20261211-01M9HZ2EGG2M2ERKH66SY9ZY1D"


@pytest.fixture
def env(tmp_path):
    work, bare = make_store_repo(tmp_path)
    backend = make_bare_remote(tmp_path, "api", {"src/orders/Order.java": "class Order {}\n"})
    write_config(
        work,
        repos=[repo_entry("org/api", "backend", backend), repo_entry("org/web", "frontend", backend)],
    )
    config = Config.load(work)
    store = TaskStore(work, config, actor=Actor("user", "alice"))
    return SimpleNamespace(
        work=work,
        bare=bare,
        config=config,
        store=store,
        base_sha=git(backend, "rev-parse", "dev"),
    )


def test_task_id_uses_utc_date_and_eight_char_suffix(monkeypatch):
    calls = []

    def fake_urandom(size):
        calls.append(size)
        return b"\x00\x00\x00\x00\x01"

    monkeypatch.setattr(ids.os, "urandom", fake_urandom)
    before_midnight = datetime(2026, 12, 26, 23, 59, 59, tzinfo=timezone.utc)
    after_midnight = before_midnight + timedelta(seconds=1)

    first = ids.task_id(int(before_midnight.timestamp() * 1000))
    second = ids.task_id(int(after_midnight.timestamp() * 1000))

    assert first == "ho-20261226-00000001"
    assert second == "ho-20261227-00000001"
    assert len(first) == 20
    assert calls == [5, 5]
    assert ids.is_task_id(first) and ids.is_task_id(second)


def test_task_id_encodes_all_40_random_bits(monkeypatch):
    monkeypatch.setattr(ids.os, "urandom", lambda size: b"\xff" * size)
    value = ids.task_id(0)
    assert value == "ho-19700101-ZZZZZZZZ"
    assert len(value.rsplit("-", 1)[1]) == 8


def test_event_ulid_remains_26_chars(monkeypatch):
    monkeypatch.setattr(ids.os, "urandom", lambda size: bytes(size))
    value = ids.ulid()
    assert len(value) == 26
    assert ids.is_ulid(value)


@pytest.mark.parametrize("task_id", [NEW_ID, LEGACY_ID])
def test_is_task_id_accepts_new_and_legacy_formats(task_id):
    assert ids.is_task_id(task_id)


@pytest.mark.parametrize(
    "value",
    [
        "ho-20261226-0000000",
        "ho-20261226-000000001",
        "ho-2026122-00000001",
        "ho-20261226-0000000I",
        "ho-20261226-abcdefgh",
        "ho-20261211-01M9HZ2EGG2M2ERKH66SY9ZY1D0",
        "ho-20261211-01m9hz2egg2m2erkh66sy9zy1d",
        "ho-20261226-00000001/../other",
        "",
        None,
        123,
    ],
)
def test_is_task_id_rejects_malformed_values(value):
    assert not ids.is_task_id(value)


def test_store_persists_and_validates_both_task_id_formats(env):
    for task_id in (NEW_ID, LEGACY_ID):
        created = env.store.create(make_task(task_id, base_sha=env.base_sha))

        assert created["id"] == task_id
        assert env.store.peek(task_id)["id"] == task_id
        event_files = list(env.store.event_dir(task_id).glob("*.json"))
        assert len(event_files) == 1
        event = json.loads(event_files[0].read_text(encoding="utf-8"))
        assert event["task_id"] == task_id
        assert ids.is_ulid(event["event_id"])
        assert schema.errors_for("task", env.store.peek(task_id)) == []
        assert schema.errors_for("event", event) == []

    malformed = "ho-20261226-0000000I"
    assert schema.errors_for("task", make_task(malformed, base_sha=env.base_sha))
    assert schema.errors_for("event", {**event, "task_id": malformed})


@pytest.mark.parametrize("task_id", [NEW_ID, LEGACY_ID])
def test_notification_accepts_both_task_id_formats(task_id):
    payload = notification.task_created_payload(task_id=task_id, revision=1, store_commit="a" * 40)
    notification._validate_payload(payload)


@pytest.mark.parametrize("task_id", ["ho-20261226-0000000", "ho-20261226-0000000I", "ho-20261226-abcdefgh"])
def test_notification_rejects_malformed_task_id(task_id):
    payload = notification.task_created_payload(task_id=task_id, revision=1, store_commit="a" * 40)
    with pytest.raises(SchemaError, match="task_id"):
        notification._validate_payload(payload)


@pytest.mark.parametrize("task_id", [NEW_ID, LEGACY_ID])
def test_commit_message_strips_and_drops_both_task_id_formats(task_id):
    assert strip_task_ids(f"修复订单校验 {task_id}").strip() == "修复订单校验"

    raw = (
        "feat: 修复订单校验\n\n"
        f"任务 {task_id} 已完成。\n\n"
        "- 补充空订单与重复订单的校验"
    )
    message = normalize(raw)
    assert message.splitlines()[0] == "feat: 修复订单校验"
    assert task_id not in message and "已完成" not in message
    assert "补充空订单与重复订单的校验" in message


@pytest.mark.parametrize("task_id", [NEW_ID, LEGACY_ID])
def test_fallback_and_compose_do_not_leak_short_or_legacy_task_id(task_id):
    message = fallback(
        f"修复订单 {task_id}",
        ["src/orders/OrderValidator.java"],
        summary=f"任务 {task_id} 已完成",
        executor="zcode",
    )
    assert message.splitlines()[0] == "zcode: 修复订单"
    assert task_id not in message
    assert "- src/orders/OrderValidator.java" in message

    composed = compose(
        f"feat: 修复订单 {task_id}",
        "修复订单校验",
        ["src/orders/OrderValidator.java"],
        executor="zcode",
    )
    assert composed.splitlines()[0] == "zcode: 修复订单校验"
    assert task_id not in composed


def test_new_task_id_retries_until_candidate_is_unused(env, monkeypatch):
    env.store.create(make_task(NEW_ID, base_sha=env.base_sha))
    candidates = iter([NEW_ID, OTHER_ID])
    calls = []

    def fake_task_id():
        value = next(candidates)
        calls.append(value)
        return value

    monkeypatch.setattr(ids, "task_id", fake_task_id)

    assert env.store.new_task_id() == OTHER_ID
    assert calls == [NEW_ID, OTHER_ID]


def test_new_task_id_stops_after_retry_budget(env, monkeypatch):
    env.store.create(make_task(NEW_ID, base_sha=env.base_sha))
    calls = []

    def always_taken():
        calls.append(NEW_ID)
        return NEW_ID

    monkeypatch.setattr(ids, "task_id", always_taken)
    with pytest.raises(ConflictError, match="连续撞号"):
        env.store.new_task_id()
    assert len(calls) == store_module._TASK_ID_MAX_ATTEMPTS


def test_create_regenerates_collision_before_validation_and_before_write(env):
    original = env.store.create(make_task(NEW_ID, base_sha=env.base_sha, requirement="已有任务"))
    candidates = iter([NEW_ID, OTHER_ID])
    before_write_ids = []

    def regenerate():
        try:
            return next(candidates)
        except StopIteration:  # pragma: no cover - 断言前多调用一次时给出清晰失败
            pytest.fail("撞号后换号次数超出预期")

    created = env.store.create(
        make_task(NEW_ID, base_sha=env.base_sha, requirement="新任务"),
        regenerate_id=regenerate,
        before_write=lambda task: before_write_ids.append(task["id"]),
    )

    assert created["id"] == OTHER_ID
    assert before_write_ids == [OTHER_ID]
    assert env.store.peek(NEW_ID)["requirement"] == original["requirement"]
    assert env.store.peek(OTHER_ID)["requirement"] == "新任务"
    event_files = list(env.store.event_dir(OTHER_ID).glob("*.json"))
    assert len(event_files) == 1
    assert json.loads(event_files[0].read_text(encoding="utf-8"))["task_id"] == OTHER_ID


def test_create_regeneration_stops_after_retry_budget_without_writing(env):
    env.store.create(make_task(NEW_ID, base_sha=env.base_sha, requirement="已有任务"))
    calls = []

    def always_taken():
        calls.append(NEW_ID)
        return NEW_ID

    with pytest.raises(ConflictError, match="连续撞号"):
        env.store.create(
            make_task(NEW_ID, base_sha=env.base_sha, requirement="新任务"),
            regenerate_id=always_taken,
        )

    assert len(calls) == store_module._TASK_ID_MAX_ATTEMPTS
    assert env.store.peek(NEW_ID)["requirement"] == "已有任务"
    assert not env.store.task_path(FRESH_ID).exists()


def test_create_regenerates_when_sync_reveals_id_taken_on_remote(env, tmp_path, monkeypatch):
    other_writer = tmp_path / "other-writer"
    git(tmp_path, "clone", str(env.bare), str(other_writer))
    other_store = TaskStore(other_writer, env.config, actor=Actor("user", "bob"))
    other_store.create(make_task(OTHER_ID, base_sha=env.base_sha, requirement="远端已有任务"))

    # 本地生成时还看不到远端的新任务；create 内的 sync 才发现撞号。
    candidates = iter([OTHER_ID, FRESH_ID])
    calls = []

    def fake_task_id():
        value = next(candidates)
        calls.append(value)
        return value

    monkeypatch.setattr(ids, "task_id", fake_task_id)
    initial_id = env.store.new_task_id()
    assert initial_id == OTHER_ID
    assert not env.store.task_path(OTHER_ID).exists()

    created = env.store.create(
        make_task(initial_id, base_sha=env.base_sha, requirement="本地新任务"),
        regenerate_id=env.store.new_task_id,
    )

    assert created["id"] == FRESH_ID
    assert calls == [OTHER_ID, FRESH_ID]
    assert env.store.peek(OTHER_ID)["requirement"] == "远端已有任务"
    assert env.store.peek(FRESH_ID)["requirement"] == "本地新任务"
    for task_id, requirement in ((OTHER_ID, "远端已有任务"), (FRESH_ID, "本地新任务")):
        saved = env.store.peek(task_id)
        assert saved["requirement"] == requirement
        event_files = list(env.store.event_dir(task_id).glob("*.json"))
        assert len(event_files) == 1
        assert json.loads(event_files[0].read_text(encoding="utf-8"))["task_id"] == task_id


@pytest.mark.parametrize("advance_peer", [False, True])
@pytest.mark.parametrize("auto_id", [False, True])
def test_create_recovers_from_collision_at_push(env, tmp_path, advance_peer, auto_id):
    other = tmp_path / "other-writer"
    git(tmp_path, "clone", str(env.bare), str(other))
    peer = TaskStore(other, env.config)
    writes = []

    def before_write(task):
        writes.append(task["id"])
        if task["id"] != NEW_ID:
            return
        peer.create(make_task(NEW_ID, base_sha=env.base_sha, requirement="对方任务"))
        if advance_peer:
            peer.update(
                NEW_ID, expected_revision=1, mutate=lambda row: row.update(title="对方已更新"),
                event_type="audit.correction_recorded", summary="对方已更新",
            )

    # 与本次创建无关的未跟踪文件既不能被顺带提交，也不能被清掉。
    untracked = env.work / "artifacts" / "unrelated.txt"
    untracked.write_text("keep", encoding="utf-8")
    task = make_task(NEW_ID, base_sha=env.base_sha, requirement="本次任务")
    if auto_id:
        created = env.store.create(task, before_write=before_write, regenerate_id=lambda: FRESH_ID)
        assert created["id"] == FRESH_ID
        assert env.store.get(FRESH_ID)["requirement"] == "本次任务"
        assert created["_commit"] == git(env.bare, "rev-parse", "main")
        assert len(list(env.store.event_dir(FRESH_ID).glob("*.json"))) == 1
        assert writes == [NEW_ID, FRESH_ID]
    else:
        with pytest.raises(ConflictError, match="任务已存在"):
            env.store.create(task, before_write=before_write)
        assert writes == [NEW_ID]
    # 手动 ID 冲突也不能把 clone 卡死；远端只能保留赢家的任务和事件。
    assert env.store.get(NEW_ID)["requirement"] == "对方任务"
    assert env.store.get(NEW_ID)["revision"] == (2 if advance_peer else 1)
    assert len(list(env.store.event_dir(NEW_ID).glob("*.json"))) == (2 if advance_peer else 1)
    assert untracked.read_text(encoding="utf-8") == "keep"
    assert "artifacts/unrelated.txt" not in git(env.bare, "ls-tree", "-r", "--name-only", "main")


def test_sync_keeps_local_unpublished_creation_when_peer_has_newer_revision(env, tmp_path):
    peer_root = tmp_path / "other-writer"
    git(tmp_path, "clone", str(env.bare), str(peer_root))
    offline = TaskStore(env.work, env.config, push=False)
    peer = TaskStore(peer_root, env.config)
    local = offline.create(make_task(NEW_ID, base_sha=env.base_sha, requirement="未发布的新任务"))
    peer.create(make_task(NEW_ID, base_sha=env.base_sha, requirement="对方任务"))
    peer.update(
        NEW_ID, expected_revision=1, mutate=lambda row: row.update(title="对方已更新"),
        event_type="audit.correction_recorded", summary="对方已更新",
    )
    with pytest.raises(GitError, match="rebase 失败"):
        env.store.sync()
    assert git(env.work, "rev-parse", "HEAD") == local["_commit"]
    assert env.store.peek(NEW_ID)["requirement"] == "未发布的新任务"
