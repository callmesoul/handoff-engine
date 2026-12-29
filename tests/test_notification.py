"""局域网主动通知：签名、outbox 重试、inbox 幂等与监听边界。"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from handoff import notification
from handoff.config import NotificationConfig, SecretsConfig
from handoff.errors import ConfigError, ExecutionError, SchemaError
from handoff.secrets import task_secret_path
from handoff.verifier import _substitute, _validate_secret_sink


SECRET = "test-secret-that-is-at-least-32-bytes-long"
TASK_A = "ho-20261105-01M6N7G5YSV1FK8AQ7BSX19Y0S"
TASK_B = "ho-20261105-01M6N7G5YSV1FK8AQ7BSX19Y0T"


def config(tmp_path, **overrides):
    base = NotificationConfig(
        secret_env="HANDOFF_TEST_NOTIFY_SECRET",
        outbox_database=str(tmp_path / "outbox.sqlite3"),
        inbox_database=str(tmp_path / "inbox.sqlite3"),
        listen_host="127.0.0.1",
        listen_port=0,
        request_timeout_seconds=2,
        retry_initial_seconds=0.01,
        retry_max_seconds=0.1,
    )
    return replace(base, **overrides)


def _bind_secret_refs(cfg, root, refs, bindings=None):
    object.__setattr__(
        cfg,
        "_app_config",
        SimpleNamespace(
            root=root,
            secrets=SecretsConfig(
                refs={k: str(v) for k, v in refs.items()},
                bindings=dict(bindings or {}),
            ),
            checks=SimpleNamespace(repo_scripts={}, test_suites={}),
        ),
    )
    return cfg


def payload():
    return notification.task_created_payload(
        task_id="ho-20261105-01M6N7G5YSV1FK8AQ7BSX19Y0S",
        revision=1,
        store_commit="a" * 40,
    )


def test_signed_notification_round_trip_and_duplicate(tmp_path, monkeypatch):
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    wake = threading.Event()
    receiver_config = config(tmp_path)
    server = notification.WakeServer(tmp_path, receiver_config, wake)
    host, port = server.start()
    try:
        sender_config = replace(receiver_config, url=f"http://{host}:{port}{notification.WAKE_PATH}")
        notifier = notification.Notifier(tmp_path, sender_config)
        event = payload()
        event_id = notifier.enqueue(event)

        result = notifier.send_due(event_id=event_id)
        assert result == {"sent": 1, "failed": 0, "pending": 0, "errors": []}
        assert wake.wait(1)
        assert server.inbox.count() == 1
        assert notifier.outbox.status(event_id)["delivered_at"] is not None

        # 至少一次投递允许重复；接收端按 event_id 幂等，不会生成第二条 inbox。
        row = notifier.outbox.status(event_id)
        notifier._send(row, SECRET.encode("utf-8"))
        assert server.inbox.count() == 1
    finally:
        server.stop()


def test_secret_preflight_checks_both_sides_and_same_value(tmp_path, monkeypatch):
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    monkeypatch.delenv("SAAS_TEST_SESSION_COOKIE", raising=False)
    frontend_root = tmp_path / "frontend"
    backend_root = tmp_path / "backend"
    frontend_root.mkdir()
    backend_root.mkdir()
    frontend_secret = frontend_root / "session.cookie"
    backend_secret = backend_root / "session.cookie"
    frontend_secret.write_text("shared-cookie\n", encoding="utf-8")
    backend_secret.write_text("shared-cookie\n", encoding="utf-8")

    wake = threading.Event()
    receiver = _bind_secret_refs(
        config(backend_root), backend_root, {"saas-session": backend_secret},
        {"SAAS_TEST_SESSION_COOKIE": "saas-session"},
    )
    server = notification.WakeServer(backend_root, receiver, wake)
    host, port = server.start()
    try:
        sender = replace(
            config(frontend_root),
            url=f"http://{host}:{port}{notification.WAKE_PATH}",
        )
        _bind_secret_refs(sender, frontend_root, {"saas-session": frontend_secret}, {"SAAS_TEST_SESSION_COOKIE": "saas-session"})
        requirement = [{
            "ref": "saas-session", "env": "SAAS_TEST_SESSION_COOKIE", "same_value": True
        }]
        result = notification.preflight_secrets(
            frontend_root, sender, requirement, task_id=TASK_A
        )

        assert result["status"] == "passed"
        assert result["checked"] == requirement
        assert isinstance(result["request_id"], str)
        assert not wake.is_set()
        assert server.inbox.count() == 0

        frontend_secret.write_text("new-template", encoding="utf-8")
        backend_secret.write_text("new-template", encoding="utf-8")
        assert notification.preflight_secrets(
            frontend_root, sender, requirement, task_id=TASK_B
        )["status"] == "passed"
        for cfg in (sender._app_config, receiver._app_config):
            assert task_secret_path(cfg, TASK_A, "saas-session").read_text() == "shared-cookie"
            assert task_secret_path(cfg, TASK_B, "saas-session").read_text() == "new-template"
    finally:
        server.stop()


def test_secret_preflight_rejects_secret_missing_on_backend(tmp_path, monkeypatch):
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    monkeypatch.delenv("SAAS_TEST_SESSION_COOKIE", raising=False)
    frontend_root = tmp_path / "frontend"
    backend_root = tmp_path / "backend"
    frontend_root.mkdir()
    backend_root.mkdir()
    frontend_secret = frontend_root / "session.cookie"
    frontend_secret.write_text("frontend-only", encoding="utf-8")

    receiver = _bind_secret_refs(
        config(backend_root), backend_root, {},
        {"SAAS_TEST_SESSION_COOKIE": "ref"},
    )
    server = notification.WakeServer(backend_root, receiver, threading.Event())
    host, port = server.start()
    try:
        sender = replace(config(frontend_root), url=f"http://{host}:{port}{notification.WAKE_PATH}")
        _bind_secret_refs(sender, frontend_root, {"ref": frontend_secret}, {"SAAS_TEST_SESSION_COOKIE": "ref"})
        with pytest.raises(ExecutionError, match="后端缺少"):
            notification.preflight_secrets(
                frontend_root,
                sender,
                [{"ref": "ref", "env": "SAAS_TEST_SESSION_COOKIE", "same_value": True}],
                task_id=TASK_A,
            )
    finally:
        server.stop()


def test_secret_preflight_rejects_remote_mismatch_without_leaking_values(tmp_path, monkeypatch):
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    monkeypatch.delenv("SAAS_TEST_SESSION_COOKIE", raising=False)
    frontend_root = tmp_path / "frontend"
    backend_root = tmp_path / "backend"
    frontend_root.mkdir()
    backend_root.mkdir()
    frontend_secret = frontend_root / "session.cookie"
    backend_secret = backend_root / "session.cookie"
    frontend_secret.write_text("frontend-canary", encoding="utf-8")
    backend_secret.write_text("backend-canary", encoding="utf-8")

    receiver = _bind_secret_refs(
        config(backend_root), backend_root, {"ref": backend_secret},
        {"SAAS_TEST_SESSION_COOKIE": "ref"},
    )
    server = notification.WakeServer(backend_root, receiver, threading.Event())
    host, port = server.start()
    try:
        sender = replace(config(frontend_root), url=f"http://{host}:{port}{notification.WAKE_PATH}")
        _bind_secret_refs(sender, frontend_root, {"ref": frontend_secret}, {"SAAS_TEST_SESSION_COOKIE": "ref"})
        with pytest.raises(ExecutionError) as excinfo:
            notification.preflight_secrets(
                frontend_root,
                sender,
                [{"ref": "ref", "env": "SAAS_TEST_SESSION_COOKIE", "same_value": True}],
                task_id=TASK_A,
            )
        message = str(excinfo.value)
        assert "值不一致" in message
        assert "frontend-canary" not in message
        assert "backend-canary" not in message
    finally:
        server.stop()


def _bind_provision_backend(cfg, root, *, enabled=True, refs=(), provision_dir=None):
    """给后端 listener 的应用配置打上 provision_enabled / provision_refs。"""
    app_cfg = getattr(cfg, "_app_config", None)
    if app_cfg is None:
        app_cfg = SimpleNamespace(root=root, secrets=None, checks=SimpleNamespace(repo_scripts={}, test_suites={}))
        object.__setattr__(cfg, "_app_config", app_cfg)
    from handoff.config import SecretsConfig

    sc = SecretsConfig(
        provision_enabled=enabled,
        provision_refs=tuple(refs),
        provision_dir=provision_dir or ".handoff-run/secrets",
    )
    app_cfg.secrets = sc
    return sc


def test_secret_provision_writes_backend_file_then_preflight_passes(tmp_path, monkeypatch):
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    monkeypatch.delenv("SAAS_TEST_SESSION_COOKIE", raising=False)
    frontend_root = tmp_path / "frontend"
    backend_root = tmp_path / "backend"
    frontend_root.mkdir()
    backend_root.mkdir()
    frontend_secret = frontend_root / "session.cookie"
    frontend_secret.write_text("shared-cookie\n", encoding="utf-8")

    wake = threading.Event()
    receiver = config(backend_root)
    _bind_provision_backend(receiver, backend_root, refs=("saas-session",))
    server = notification.WakeServer(backend_root, receiver, wake)
    host, port = server.start()
    try:
        sender = replace(config(frontend_root), url=f"http://{host}:{port}{notification.WAKE_PATH}")
        _bind_secret_refs(sender, frontend_root, {"saas-session": frontend_secret}, {"SAAS_TEST_SESSION_COOKIE": "saas-session"})
        requirement = [{
            "ref": "saas-session", "env": "SAAS_TEST_SESSION_COOKIE", "same_value": True
        }]

        # 后端此刻没有该 secret：provision 把它经签名通道加密推送过去。
        result = notification.provision_secrets(
            frontend_root, sender, requirement, task_id=TASK_A
        )
        assert result["status"] == "written"
        assert result["written"] == ["saas-session"]
        assert not wake.is_set()
        assert server.inbox.count() == 0

        written = task_secret_path(receiver._app_config, TASK_A, "saas-session")
        assert written.is_file()
        # resolver 读取时会去掉末尾换行，写入的是规范化后的值。
        assert written.read_text(encoding="utf-8") == "shared-cookie"
        assert not (backend_root / ".handoff-run" / "secrets" / "refs.json").exists()

        # 后端只读取本任务快照，随后的 preflight 直接通过。
        pre = notification.preflight_secrets(
            frontend_root, sender, requirement, task_id=TASK_A
        )
        assert pre["status"] == "passed"
    finally:
        server.stop()


def test_secret_provision_isolates_same_reference_by_task_and_survives_restart(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    monkeypatch.delenv("SAAS_TEST_SESSION_COOKIE", raising=False)
    frontend_root = tmp_path / "frontend"
    backend_root = tmp_path / "backend"
    frontend_root.mkdir()
    backend_root.mkdir()
    frontend_secret = frontend_root / "session.cookie"

    receiver = config(backend_root)
    _bind_provision_backend(receiver, backend_root, refs=("saas-session",))
    server = notification.WakeServer(backend_root, receiver, threading.Event())
    host, port = server.start()
    sender = replace(
        config(frontend_root), url=f"http://{host}:{port}{notification.WAKE_PATH}"
    )
    _bind_secret_refs(
        sender,
        frontend_root,
        {"saas-session": frontend_secret},
        {"SAAS_TEST_SESSION_COOKIE": "saas-session", "OTHER_COOKIE": "saas-session"},
    )
    requirement = [{
        "ref": "saas-session",
        "env": "SAAS_TEST_SESSION_COOKIE",
        "same_value": True,
    }]
    try:
        frontend_secret.write_text("cookie-a", encoding="utf-8")
        notification.provision_secrets(
            frontend_root, sender, requirement, task_id=TASK_A
        )
        with pytest.raises(ExecutionError, match="未在后端本机授权"):
            notification.preflight_secrets(
                frontend_root, sender, [{**requirement[0], "env": "OTHER_COOKIE"}],
                task_id=TASK_A,
            )
        frontend_secret.write_text("cookie-b", encoding="utf-8")
        notification.provision_secrets(
            frontend_root, sender, requirement, task_id=TASK_B
        )
    finally:
        server.stop()

    assert task_secret_path(receiver._app_config, TASK_A, "saas-session").read_text(
        encoding="utf-8"
    ) == "cookie-a"
    assert task_secret_path(receiver._app_config, TASK_B, "saas-session").read_text(
        encoding="utf-8"
    ) == "cookie-b"

    # 新进程配置不依赖 refs.json；任务路径本身即可恢复隔离后的值。
    restarted = config(backend_root)
    _bind_provision_backend(restarted, backend_root, refs=("saas-session",))
    restarted_server = notification.WakeServer(
        backend_root, restarted, threading.Event()
    )
    host, port = restarted_server.start()
    try:
        restarted_sender = replace(
            sender, url=f"http://{host}:{port}{notification.WAKE_PATH}"
        )
        _bind_secret_refs(
            restarted_sender,
            frontend_root,
            {"saas-session": frontend_secret},
            {"SAAS_TEST_SESSION_COOKIE": "saas-session"},
        )
        assert notification.preflight_secrets(
            frontend_root, restarted_sender, requirement, task_id=TASK_A
        )["status"] == "passed"
        assert notification.preflight_secrets(
            frontend_root, restarted_sender, requirement, task_id=TASK_B
        )["status"] == "passed"

        app = restarted._app_config
        base_url = "https://acceptance.example"
        header = "{env:SAAS_TEST_SESSION_COOKIE}"
        check = {"type": "http", "url": "{base_url}/test", "headers": {"Cookie": header}}
        for task_id, expected in [(TASK_A, "cookie-a"), (TASK_B, "cookie-b")]:
            task = {"id": task_id, "required_secrets": requirement}
            assert _validate_secret_sink(check, "url", base_url, app, task)
            assert _substitute(header, base_url, app, task) == expected
        unprovisioned = {"id": notification.ids.task_id(), "required_secrets": requirement}
        with pytest.raises(SchemaError, match="未在本机"):
            _validate_secret_sink(check, "url", base_url, app, unprovisioned)
    finally:
        restarted_server.stop()


def test_secret_provision_rejected_when_backend_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    monkeypatch.delenv("SAAS_TEST_SESSION_COOKIE", raising=False)
    frontend_root = tmp_path / "frontend"
    backend_root = tmp_path / "backend"
    frontend_root.mkdir()
    backend_root.mkdir()
    frontend_secret = frontend_root / "session.cookie"
    frontend_secret.write_text("shared-cookie\n", encoding="utf-8")

    receiver = config(backend_root)
    _bind_provision_backend(receiver, backend_root, enabled=False)
    server = notification.WakeServer(backend_root, receiver, threading.Event())
    host, port = server.start()
    try:
        sender = replace(config(frontend_root), url=f"http://{host}:{port}{notification.WAKE_PATH}")
        _bind_secret_refs(sender, frontend_root, {"saas-session": frontend_secret}, {"SAAS_TEST_SESSION_COOKIE": "saas-session"})
        with pytest.raises(ExecutionError, match="未开启密钥自动写入"):
            notification.provision_secrets(
                frontend_root,
                sender,
                [{
                    "ref": "saas-session",
                    "env": "SAAS_TEST_SESSION_COOKIE",
                    "same_value": True,
                }],
                task_id=TASK_A,
            )
    finally:
        server.stop()


def test_secret_provision_rejects_unauthorized_ref(tmp_path, monkeypatch):
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    monkeypatch.delenv("SAAS_TEST_SESSION_COOKIE", raising=False)
    frontend_root = tmp_path / "frontend"
    backend_root = tmp_path / "backend"
    frontend_root.mkdir()
    backend_root.mkdir()
    frontend_secret = frontend_root / "session.cookie"
    frontend_secret.write_text("shared-cookie\n", encoding="utf-8")

    receiver = config(backend_root)
    _bind_provision_backend(receiver, backend_root, refs=("allowed-ref",))
    server = notification.WakeServer(backend_root, receiver, threading.Event())
    host, port = server.start()
    try:
        sender = replace(config(frontend_root), url=f"http://{host}:{port}{notification.WAKE_PATH}")
        _bind_secret_refs(sender, frontend_root, {"saas-session": frontend_secret}, {"SAAS_TEST_SESSION_COOKIE": "saas-session"})
        with pytest.raises(ExecutionError, match="不在后端"):
            notification.provision_secrets(
                frontend_root,
                sender,
                [{
                    "ref": "saas-session",
                    "env": "SAAS_TEST_SESSION_COOKIE",
                    "same_value": True,
                }],
                task_id=TASK_A,
            )
    finally:
        server.stop()


def test_secret_preflight_without_requirements_never_connects(tmp_path):
    cfg = config(tmp_path, url="http://127.0.0.1:1/v1/handoff/wake")
    assert notification.preflight_secrets(tmp_path, cfg, []) == {
        "status": "not_required", "checked": []
    }


def test_notification_ignores_env_proxy(tmp_path, monkeypatch):
    """局域网完成通知必须直连，不能被 shell 注入的 HTTP_PROXY 劫持成超时。"""
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    server = notification.WakeServer(tmp_path, config(tmp_path), threading.Event())
    host, port = server.start()
    try:
        sender = replace(config(tmp_path), url=f"http://{host}:{port}{notification.WAKE_PATH}")
        notifier = notification.Notifier(tmp_path, sender)
        event_id = notifier.enqueue(payload())
        result = notifier.send_due(event_id=event_id)
        assert result == {"sent": 1, "failed": 0, "pending": 0, "errors": []}
    finally:
        server.stop()


def test_bad_signature_stays_pending_for_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("HANDOFF_RECEIVER_SECRET", SECRET)
    receiver = config(tmp_path, secret_env="HANDOFF_RECEIVER_SECRET")
    server = notification.WakeServer(tmp_path, receiver, threading.Event())
    host, port = server.start()
    try:
        monkeypatch.setenv("HANDOFF_SENDER_SECRET", "different-secret-that-is-also-32-bytes")
        sender = replace(
            receiver,
            secret_env="HANDOFF_SENDER_SECRET",
            url=f"http://{host}:{port}{notification.WAKE_PATH}",
        )
        notifier = notification.Notifier(tmp_path, sender)
        event_id = notifier.enqueue(payload())
        result = notifier.send_due(event_id=event_id)
        assert result["sent"] == 0
        assert result["failed"] == 1
        assert result["pending"] == 1
        assert "签名无效" in result["errors"][0]["error"]
        assert server.inbox.count() == 0
    finally:
        server.stop()


def test_lan_bind_requires_source_allowlist(tmp_path, monkeypatch):
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    server = notification.WakeServer(tmp_path, config(tmp_path), threading.Event())
    with pytest.raises(ConfigError) as excinfo:
        server.start("0.0.0.0", 0)
    assert "allowed_cidrs" in str(excinfo.value)


def test_missing_secret_is_not_silently_accepted(tmp_path, monkeypatch):
    monkeypatch.delenv("HANDOFF_TEST_NOTIFY_SECRET", raising=False)
    monkeypatch.delenv("HANDOFF_TEST_NOTIFY_SECRET_FILE", raising=False)
    with pytest.raises(ConfigError):
        notification.WakeServer(tmp_path, config(tmp_path), threading.Event())


def test_secret_can_be_loaded_from_systemd_credential_file(tmp_path, monkeypatch):
    secret_file = tmp_path / "handoff-notify-secret"
    secret_file.write_text(f"{SECRET}\n", encoding="utf-8")
    monkeypatch.delenv("HANDOFF_TEST_NOTIFY_SECRET", raising=False)
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET_FILE", str(secret_file))

    assert notification.load_secret(config(tmp_path)) == SECRET.encode("utf-8")


def test_terminal_event_is_only_enqueued_for_background_delivery(tmp_path, monkeypatch):
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    notify_config = config(
        tmp_path,
        completion_url=f"http://127.0.0.1:9{notification.COMPLETE_PATH}",
    )
    task = {
        "id": "ho-20261105-01M6N7G5YSV1FK8AQ7BSX19Y0S",
        "revision": 2,
        "status": "verified",
        "deployment": {"observed_sha": "b" * 40},
        "source": {"repo": "org/web"},
    }

    result = notification.emit_task_completed(tmp_path, notify_config, task, "a" * 40)

    assert result["status"] == "pending"
    assert result["delivery"] == "background_notifier"
    row = notification.Outbox(notify_config.outbox_path(tmp_path)).status(result["event_id"])
    assert row["attempts"] == 0
    assert row["delivered_at"] is None
    assert row["last_error"] is None


TASK_ID = "ho-20261105-01M6N7G5YSV1FK8AQ7BSX19Y0S"


def completed_payload(task_id=TASK_ID, *, store_commit="c" * 40):
    return {
        "schema_version": 1,
        "event_id": notification.ids.ulid(),
        "type": "task.completed",
        "task_id": task_id,
        "revision": 2,
        "store_commit": store_commit,
        "occurred_at": "2026-11-16T10:00:00+08:00",
        "status": "verified",
        "observed_sha": "b" * 40,
        "source_repo": "org/web",
    }


def terminal_task(**overrides):
    task = {
        "id": TASK_ID,
        "status": "verified",
        "revision": 2,
        "_commit": "c" * 40,
        "deployment": {"observed_sha": "b" * 40},
        "source": {"repo": "org/web"},
    }
    task.update(overrides)
    return task


def test_replay_reuses_original_payload_but_gets_new_event_id(tmp_path, monkeypatch):
    """手动重发必须换 event_id，否则前端 inbox 会判重吞掉。"""
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    seen: list[dict] = []
    receiver_cfg = config(tmp_path)
    server = notification.WakeServer(tmp_path, receiver_cfg, on_event=seen.append)
    host, port = server.start()
    try:
        target = f"http://{host}:{port}{notification.COMPLETE_PATH}"
        sender_cfg = replace(receiver_cfg, completion_url=target)
        notifier = notification.Notifier(tmp_path, sender_cfg)
        original = completed_payload()
        notifier.outbox.enqueue(original, target)
        notifier.outbox.delivered(original["event_id"])

        result = notification.replay_task_completed(tmp_path, sender_cfg, terminal_task())

        assert result["status"] == "sent"
        assert result["delivered"] is True
        assert result["target"] == target
        assert result["payload_source"] == "outbox"
        assert result["event_id"] != original["event_id"]
        assert result["revision"] == 2
        assert result["store_commit"] == "c" * 40
        assert len(seen) == 1
        assert seen[0]["event_id"] == result["event_id"]
        assert seen[0]["status"] == "verified"
        assert server.inbox.count() == 1
        assert notifier.outbox.status(result["event_id"])["delivered_at"] is not None
    finally:
        server.stop()


def test_replay_finds_frontend_target_from_inbox_reply_url(tmp_path, monkeypatch):
    """后端没配 completion_url 时，从前端 hello 事件的 reply_url 反查 192.168.1.3。"""
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    seen: list[dict] = []
    receiver_cfg = config(tmp_path)
    server = notification.WakeServer(tmp_path, receiver_cfg, on_event=seen.append)
    host, port = server.start()
    try:
        target = f"http://{host}:{port}{notification.COMPLETE_PATH}"
        created = notification.task_created_payload(
            task_id=TASK_ID, revision=1, store_commit="a" * 40, reply_url=target
        )
        notification.Inbox(receiver_cfg.inbox_path(tmp_path)).record(
            created,
            body=notification._json_bytes(created),
            client_ip="192.168.1.3",
        )

        # 没有任何 outbox 历史，只能从 task 现场构造，目标来自 inbox
        result = notification.replay_task_completed(tmp_path, receiver_cfg, terminal_task())

        assert result["status"] == "sent"
        assert result["payload_source"] == "task"
        assert result["target"] == target
        assert len(seen) == 1
        assert seen[0]["revision"] == 2
    finally:
        server.stop()


def test_replay_dry_run_does_not_deliver(tmp_path, monkeypatch):
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    target = f"http://127.0.0.1:9{notification.COMPLETE_PATH}"
    cfg = config(tmp_path, completion_url=target)
    notifier = notification.Notifier(tmp_path, cfg)
    original = completed_payload()
    notifier.outbox.enqueue(original, target)

    result = notification.replay_task_completed(tmp_path, cfg, terminal_task(), dry_run=True)

    assert result["status"] == "dry_run"
    assert result["delivered"] is False
    assert result["target"] == target
    assert notifier.outbox.status(result["event_id"]) is None


def test_replay_rejects_non_terminal_task_and_missing_target(tmp_path, monkeypatch):
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    cfg = config(tmp_path)
    with pytest.raises(SchemaError, match="verified / failed"):
        notification.replay_task_completed(tmp_path, cfg, terminal_task(status="verifying"))

    with pytest.raises(ConfigError, match="前端回程地址"):
        notification.replay_task_completed(tmp_path, cfg, terminal_task())


def test_outbox_can_delete_records_for_selected_tasks(tmp_path):
    outbox = notification.Outbox(tmp_path / "outbox.sqlite3")
    first = payload()
    second = payload()
    second["event_id"] = notification.ids.ulid()
    second["task_id"] = "ho-20261106-01M6N7G5YSV1FK8AQ7BSX19Y0S"
    outbox.enqueue(first, "http://127.0.0.1:8788/v1/handoff/wake")
    outbox.enqueue(second, "http://127.0.0.1:8788/v1/handoff/wake")

    assert outbox.delete_tasks([first["task_id"]]) == 1
    assert outbox.status(first["event_id"]) is None
    assert outbox.status(second["event_id"]) is not None


def test_replay_uses_given_store_commit_when_task_lacks_one(tmp_path, monkeypatch):
    """`_commit` 不落任务单：从磁盘读出的任务必须靠调用方给的落盘 commit 才能重发。"""
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    seen: list[dict] = []
    cfg = config(tmp_path)
    server = notification.WakeServer(tmp_path, cfg, on_event=seen.append)
    host, port = server.start()
    try:
        target = f"http://{host}:{port}{notification.COMPLETE_PATH}"
        created = notification.task_created_payload(
            task_id=TASK_ID, revision=1, store_commit="a" * 40, reply_url=target
        )
        notification.Inbox(cfg.inbox_path(tmp_path)).record(
            created, body=notification._json_bytes(created), client_ip="192.168.1.3"
        )

        task = terminal_task()
        task.pop("_commit")

        result = notification.replay_task_completed(
            tmp_path, cfg, task, store_commit="d" * 40
        )

        assert result["status"] == "sent"
        assert result["payload_source"] == "task"
        assert result["store_commit"] == "d" * 40
        assert seen[0]["store_commit"] == "d" * 40
    finally:
        server.stop()


def test_replay_without_history_or_commit_is_explicit_error(tmp_path):
    cfg = config(tmp_path, completion_url=f"http://127.0.0.1:9{notification.COMPLETE_PATH}")
    task = terminal_task()
    task.pop("_commit")

    with pytest.raises(SchemaError, match="落盘 commit"):
        notification.replay_task_completed(tmp_path, cfg, task)


def test_reconcile_replays_terminal_tasks_missing_completion(tmp_path, monkeypatch):
    """对账给「终态但从无完成通知历史」的任务补发一次，且能投递成功。"""
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    seen: list[dict] = []
    cfg = config(tmp_path)
    server = notification.WakeServer(tmp_path, cfg, on_event=seen.append)
    host, port = server.start()
    try:
        target = f"http://{host}:{port}{notification.COMPLETE_PATH}"
        cfg = replace(cfg, completion_url=target)
        missing_task = terminal_task(id="ho-20261105-01M6N7G5YSV1FK8AQ7BSX19Y0S")
        missing_task.pop("_commit")  # 只能靠 commit_for 提供落盘 commit

        result = notification.reconcile_completed(
            tmp_path, cfg, [missing_task], lambda _id: "e" * 40
        )

        assert result["scanned"] == 1
        assert result["missing"] == [missing_task["id"]]
        assert result["failures"] == []
        assert len(result["replayed"]) == 1
        assert result["replayed"][0]["status"] == "sent"
        assert len(seen) == 1
        assert seen[0]["task_id"] == missing_task["id"]
        assert seen[0]["store_commit"] == "e" * 40
    finally:
        server.stop()


def test_reconcile_skips_existing_history_and_nonterminal(tmp_path, monkeypatch):
    """已有通知历史（哪怕 pending）与非终态任务都不应被重复补发。"""
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    cfg = config(tmp_path, completion_url=f"http://127.0.0.1:9{notification.COMPLETE_PATH}")

    # 这个任务已入队过完成通知（未投递、仍在 pending）——对账必须跳过。
    with_history = terminal_task()
    notifier = notification.Notifier(tmp_path, cfg)
    notifier.enqueue(completed_payload(), url=cfg.completion_url)
    # 非终态任务也应跳过。
    nonterminal = terminal_task(id="ho-20261105-01M6N7G5YSV1FK8AQ7BSX19Y1Z", status="verifying")

    result = notification.reconcile_completed(
        tmp_path, cfg, [with_history, nonterminal], lambda _id: "f" * 40
    )

    assert result["scanned"] == 1  # 只有 with_history 是终态
    assert result["skipped_with_history"] == 1
    assert result["missing"] == []
    assert result["replayed"] == []
    # 没有新增事件：原来那条仍在，且没有第二条 task.completed。
    assert notification.Outbox(cfg.outbox_path(tmp_path)).pending_count() == 1


def test_reconcile_dry_run_does_not_enqueue(tmp_path, monkeypatch):
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    cfg = config(tmp_path, completion_url=f"http://127.0.0.1:9{notification.COMPLETE_PATH}")
    task = terminal_task()
    task.pop("_commit")

    result = notification.reconcile_completed(
        tmp_path, cfg, [task], lambda _id: "a" * 40, dry_run=True
    )

    assert result["dry_run"] is True
    assert result["missing"] == [task["id"]]
    assert result["replayed"][0]["status"] == "dry_run"
    assert notification.Outbox(cfg.outbox_path(tmp_path)).pending_count() == 0


def evidence_task(**overrides):
    task = {
        "id": TASK_ID,
        "revision": 4,
        "attempt": 2,
        "status": "deployed",
        "deployment": {"observed_sha": "d" * 40},
        "source": {"repo": "org/web"},
        "title": "PRIVATE TITLE",
        "requirement": "PRIVATE USER CONTENT",
    }
    task.update(overrides)
    return task


def evidence_payload(task=None, *, scenario_ids=None, commit="c" * 40):
    return notification.frontend_evidence_requested_payload(
        task=task or evidence_task(),
        store_commit=commit,
        scenario_ids=scenario_ids or ["checkout.open", "checkout.cancel"],
    )


def test_evidence_payload_is_nonterminal_allowlisted_and_canonical():
    event = evidence_payload(scenario_ids=["checkout.open", "checkout.cancel", "checkout.open"])

    assert set(event) == {
        "schema_version", "event_id", "type", "task_id", "revision", "store_commit",
        "occurred_at", "observed_sha", "attempt", "scenario_ids",
    }
    assert event["type"] == "task.frontend_evidence_requested"
    assert event["attempt"] == 2
    assert event["observed_sha"] == "d" * 40
    assert event["scenario_ids"] == ["checkout.cancel", "checkout.open"]
    assert "status" not in event
    assert "source_repo" not in event
    serialized = json.dumps(event, ensure_ascii=False)
    assert "PRIVATE" not in serialized
    assert TASK_ID in notification.frontend_evidence_dedup_key(
        task_id=TASK_ID, attempt=2, observed_sha="d" * 40,
        scenario_ids=["checkout.open", "checkout.cancel"],
    )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("observed_sha", None, "observed_sha"),
        ("observed_sha", "D" * 40, "observed_sha"),
        ("attempt", True, "attempt"),
        ("attempt", -1, "attempt"),
        ("scenario_ids", [], "scenario_ids"),
        ("scenario_ids", ["checkout.open", "checkout.cancel"], "排序"),
        ("scenario_ids", ["checkout.open", "checkout.open"], "排序"),
        ("scenario_ids", ["../PRIVATE"], "格式"),
        ("title", "PRIVATE USER CONTENT", "未知字段"),
    ],
)
def test_evidence_transport_rejects_malformed_or_extra_fields(field, value, message):
    event = evidence_payload()
    event[field] = value
    with pytest.raises(SchemaError, match=message):
        notification._validate_payload(event)


def test_evidence_emission_reuses_completion_callback_and_deduplicates_once(tmp_path, monkeypatch):
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    received = []
    cfg = config(tmp_path)
    server = notification.WakeServer(tmp_path, cfg, on_event=received.append)
    host, port = server.start()
    callback = f"http://{host}:{port}{notification.COMPLETE_PATH}"
    try:
        sender_cfg = replace(
            cfg, url=f"http://{host}:{port}{notification.WAKE_PATH}", completion_url=callback
        )
        created = notification.task_created_payload(
            task_id=TASK_ID, revision=4, store_commit="a" * 40, reply_url=callback
        )
        sender = notification.Notifier(tmp_path, sender_cfg)
        assert sender.send_due(event_id=sender.enqueue(created))["sent"] == 1

        # Same task root has no local completion_url: reuse the task.created callback.
        result = notification.emit_frontend_evidence_requested(
            tmp_path, cfg, evidence_task(), "c" * 40,
            ["checkout.open", "checkout.cancel", "checkout.open"],
        )
        assert result["status"] == "pending"
        assert result["delivery"] == "background_notifier"
        assert result["duplicate"] is False
        assert result["pending"] == 1
        event_id = result["event_id"]
        row = sender.outbox.status(event_id)
        assert row["url"] == callback
        assert row["attempts"] == 0
        assert row["delivered_at"] is None
        assert json.loads(row["payload"])["scenario_ids"] == ["checkout.cancel", "checkout.open"]
        assert "PRIVATE" not in row["payload"]
        assert row["dedup_key"] == notification.frontend_evidence_dedup_key(
            task_id=TASK_ID, attempt=2, observed_sha="d" * 40,
            scenario_ids=["checkout.open", "checkout.cancel"],
        )

        # Revision/local timestamps and input ordering do not create repeat prompts.
        again = notification.emit_frontend_evidence_requested(
            tmp_path, cfg, evidence_task(revision=9), "e" * 40,
            ["checkout.cancel", "checkout.open"],
        )
        assert again["event_id"] == event_id
        assert again["duplicate"] is True
        assert again["status"] == "pending"
        assert sender.outbox.pending_count() == 1

        assert sender.send_due(event_id=event_id) == {
            "sent": 1, "failed": 0, "pending": 0, "errors": [],
        }
        assert [event["type"] for event in received] == ["task.created", "task.frontend_evidence_requested"]
        assert server.inbox.count() == 2
        assert server.inbox.completion_url(TASK_ID) == callback

        completed_view = notification.emit_frontend_evidence_requested(
            tmp_path, cfg, evidence_task(), "c" * 40,
            ["checkout.cancel", "checkout.open"],
        )
        assert completed_view["event_id"] == event_id
        assert completed_view["duplicate"] is True
        assert completed_view["status"] == "sent"
        assert sender.outbox.pending_count() == 0
    finally:
        server.stop()


def test_evidence_dedup_key_tracks_attempt_observation_and_ready_set(tmp_path, monkeypatch):
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    cfg = config(tmp_path, completion_url=f"http://127.0.0.1:9{notification.COMPLETE_PATH}")
    variants = [
        notification.emit_frontend_evidence_requested(
            tmp_path, cfg, task, "c" * 40, scenarios
        )
        for task, scenarios in [
            (evidence_task(), ["checkout.open"]),
            (evidence_task(attempt=3), ["checkout.open"]),
            (evidence_task(deployment={"observed_sha": "f" * 40}), ["checkout.open"]),
            (evidence_task(), ["checkout.open", "checkout.cancel"]),
        ]
    ]
    assert len({result["event_id"] for result in variants}) == 4
    assert all(result["duplicate"] is False for result in variants)
    assert notification.Outbox(cfg.outbox_path(tmp_path)).pending_count() == 4


def test_evidence_enqueue_failure_leaves_no_dedup_claim_and_retry_preserves_delivery(tmp_path, monkeypatch):
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    cfg = config(tmp_path, completion_url=f"http://127.0.0.1:9{notification.COMPLETE_PATH}")
    original = notification.Outbox.enqueue_unique

    def fail_insert(self, payload, url, *, dedup_key):
        raise notification.sqlite3.OperationalError("simulated disk full")

    monkeypatch.setattr(notification.Outbox, "enqueue_unique", fail_insert)
    failed = notification.emit_frontend_evidence_requested(
        tmp_path, cfg, evidence_task(), "c" * 40, ["checkout.open"]
    )
    assert failed["status"] == "error"
    assert failed["event_id"]
    assert "simulated disk full" in failed["error"]
    assert notification.Outbox(cfg.outbox_path(tmp_path)).pending_count() == 0

    monkeypatch.setattr(notification.Outbox, "enqueue_unique", original)
    retried = notification.emit_frontend_evidence_requested(
        tmp_path, cfg, evidence_task(), "c" * 40, ["checkout.open"]
    )
    assert retried["status"] == "pending"
    assert retried["duplicate"] is False
    assert retried["pending"] == 1

    # Network delivery is still the normal durable outbox retry path.
    delivery = notification.Notifier(tmp_path, cfg).send_due(event_id=retried["event_id"])
    assert delivery["failed"] == 1 and delivery["pending"] == 1
    row = notification.Outbox(cfg.outbox_path(tmp_path)).status(retried["event_id"])
    assert row["attempts"] == 1 and row["delivered_at"] is None
    retry_request = notification.emit_frontend_evidence_requested(
        tmp_path, cfg, evidence_task(), "c" * 40, ["checkout.open"]
    )
    assert retry_request["event_id"] == retried["event_id"]
    assert retry_request["duplicate"] is True
    assert notification.Outbox(cfg.outbox_path(tmp_path)).pending_count() == 1

@pytest.mark.parametrize("preexisting", [False, True], ids=["fresh", "legacy"])
def test_outbox_initialization_serializes_dedup_key_migration(tmp_path, preexisting, monkeypatch):
    """多个进程同时打开空库或旧库时，补列和唯一索引迁移不能相互碰撞。"""
    created_at = "2026-01-01T00:00:00Z"
    start = notification.parse(created_at).timestamp()
    clock = [start]
    monkeypatch.setattr(notification, "time", SimpleNamespace(time=lambda: clock[0], sleep=time.sleep))
    for round_number in range(3):
        path = tmp_path / f"outbox-{round_number}.sqlite3"
        if preexisting:
            with sqlite3.connect(path) as conn:
                conn.execute(
                    """
                    CREATE TABLE outbox (
                        event_id TEXT PRIMARY KEY,
                        url TEXT NOT NULL,
                        payload TEXT NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        next_attempt_at REAL NOT NULL,
                        last_error TEXT,
                        created_at TEXT NOT NULL,
                        delivered_at TEXT
                    )
                    """
                )
                native = notification.frontend_agent_question_payload(
                    task={"id": TASK_A, "revision": 3, "attempt": 1},
                    store_commit="c" * 40, question_id=notification.ids.ulid(),
                )
                ordinary = completed_payload(TASK_A)
                for event in (native, ordinary):
                    conn.execute(
                        "INSERT INTO outbox(event_id, url, payload, next_attempt_at, created_at) VALUES (?, ?, ?, ?, ?)",
                        (event["event_id"], f"http://127.0.0.1:9{notification.COMPLETE_PATH}",
                         notification._json_bytes(event).decode(), start, created_at),
                    )
        barrier = threading.Barrier(16)
        errors = []

        def initialize():
            try:
                barrier.wait(timeout=10)
                notification.Outbox(path)
            except Exception as exc:  # noqa: BLE001 - 聚合到主线程断言
                errors.append(exc)

        threads = [threading.Thread(target=initialize) for _ in range(16)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
            assert not thread.is_alive()
        assert errors == []

        with sqlite3.connect(path) as conn:
            assert {"dedup_key", "deadline_at", "studio_admitted"} <= {row[1] for row in conn.execute("PRAGMA table_info(outbox)")}
            indexes = {row[1] for row in conn.execute("PRAGMA index_list(outbox)")}
            assert "outbox_dedup_key" in indexes
        if preexisting:
            outbox = notification.Outbox(path)
            watermark = "2026-01-01T00:01:00Z"
            clock[0] = start + 119
            assert [row["event_id"] for row in outbox.due(watermark=watermark)] == [native["event_id"]]
            clock[0] += 1
            assert outbox.due(watermark=watermark) == []
            assert [row["event_id"] for row in outbox.due()] == [ordinary["event_id"]]


@pytest.mark.parametrize(
    "invalid",
    [
        {"question_id": "invalid; command"}, {"attempt": True}, {"attempt": 0},
        {"revision": True}, {"schema_version": True}, {"store_commit": "A" * 40},
        {"store_commit": 1}, {"occurred_at": "yesterday"}, {"questions": []},
        {"run_id": "unexpected"}, {"reply_url": "http://fake"},
    ],
)
def test_agent_question_event_accepts_only_strict_locator_fields(tmp_path, invalid):
    event = notification.frontend_agent_question_payload(
        task={"id": TASK_A, "revision": 3, "attempt": 1},
        store_commit="b" * 40, question_id=notification.ids.ulid(),
    )
    notification._validate_payload(event)
    with pytest.raises(SchemaError):
        notification.Notifier(tmp_path, config(tmp_path)).enqueue(
            {**event, **invalid}, url=f"http://127.0.0.1:9{notification.COMPLETE_PATH}",
        )


def test_agent_question_never_uses_default_or_replacement_callback(tmp_path):
    configured_url = f"http://127.0.0.1:9{notification.COMPLETE_PATH}"
    replacement_url = f"http://127.0.0.1:10{notification.COMPLETE_PATH}"
    cfg = config(tmp_path, completion_url=configured_url)
    inbox = notification.Inbox(cfg.inbox_database)
    task = {"id": TASK_A, "revision": 3, "attempt": 1}
    event = notification.task_created_payload(task_id=TASK_A, revision=1, store_commit="a" * 40)
    inbox.record(event, body=notification._json_bytes(event), client_ip="127.0.0.1")
    event = notification.task_created_payload(
        task_id=TASK_A, revision=1, store_commit="a" * 40, reply_url=replacement_url,
    )
    inbox.record(event, body=notification._json_bytes(event), client_ip="127.0.0.1")
    assert inbox.completion_url(TASK_A) == replacement_url
    result = notification.emit_frontend_agent_question(tmp_path, cfg, task, "b" * 40, notification.ids.ulid())
    assert result == {"status": "disabled", "reason": "no_task_reply_url"}
    assert notification.Notifier(tmp_path, cfg).outbox.pending_count() == 0


def test_agent_question_waits_for_late_signed_original_callback(tmp_path, monkeypatch):
    monkeypatch.setenv("HANDOFF_TEST_NOTIFY_SECRET", SECRET)
    start = notification.parse("2026-01-01T00:00:00Z").timestamp()
    clock = [start]
    monkeypatch.setattr(notification, "time", SimpleNamespace(time=lambda: clock[0], sleep=time.sleep))
    deadline = "2026-01-01T00:02:00Z"
    target = f"http://127.0.0.1:8{notification.COMPLETE_PATH}"
    cfg = config(tmp_path, completion_url=f"http://127.0.0.1:9{notification.COMPLETE_PATH}")
    server = notification.WakeServer(tmp_path, cfg)
    host, port = server.start()
    try:
        sender = notification.Notifier(tmp_path, replace(cfg, url=f"http://{host}:{port}{notification.WAKE_PATH}"))
        task = {"id": TASK_A, "revision": 3, "attempt": 1}
        question_id = notification.ids.ulid()

        def emit():
            return notification.emit_frontend_agent_question(
                tmp_path, cfg, task, "b" * 40, question_id, deadline_at=deadline,
            )

        replacement = notification.task_created_payload(
            task_id=TASK_A, revision=2, store_commit="c" * 40, reply_url=cfg.completion_url,
        )
        unrelated = notification.task_created_payload(
            task_id=TASK_B, revision=1, store_commit="a" * 40, reply_url=cfg.completion_url,
        )
        for event in (replacement, unrelated):
            assert sender.send_due(event_id=sender.enqueue(event))["sent"] == 1
        assert emit() == {"status": "awaiting_route", "reason": "missing_task_created_receipt"}
        assert sender.outbox.pending_count() == 0

        # Receive the original signed callback late; preserve the *original* deadline.
        clock[0] = start + 110
        original = notification.task_created_payload(
            task_id=TASK_A, revision=1, store_commit="a" * 40, reply_url=target,
        )
        assert sender.send_due(event_id=sender.enqueue(original))["sent"] == 1
        result = emit()
        assert result["status"] == "pending"
        row = sender.outbox.status(result["event_id"])
        assert row["url"] == target
        assert row["deadline_at"] == start + 120
        assert "deadline_at" not in json.loads(row["payload"])
        assert emit() == {**result, "duplicate": True}

        clock[0] = start + 120
        assert emit() == {"status": "expired"}
        monkeypatch.setattr(sender, "_send", lambda *_: pytest.fail("sent an expired question"))
        assert sender.send_due(event_id=result["event_id"]) == {
            "sent": 0, "failed": 0, "pending": 0, "errors": [],
        }
        assert sender.outbox.status(result["event_id"])["delivered_at"] is None
    finally:
        server.stop()
