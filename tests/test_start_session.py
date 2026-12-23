"""新会话只交接发单说明，不提前创建任务或登记 frontend session。"""

from __future__ import annotations

import argparse
import json
from types import SimpleNamespace

import pytest

from handoff import cli
from handoff.config import NotificationConfig
from handoff.errors import ExecutionError, SchemaError, TransportError


@pytest.fixture
def setup(tmp_path, monkeypatch):
    source = tmp_path / "frontend project"
    source.mkdir()
    prompt = tmp_path / "next-task.md"
    prompt.write_text("仅发起本说明中的独立任务。", encoding="utf-8")
    config = SimpleNamespace(
        root=tmp_path,
        notifications=NotificationConfig(dsh_bridge_url="http://127.0.0.1:1/custom/prompt", dsh_bridge_token_env="TEST_TOKEN"),
    )
    calls = {}

    class Bridge:
        def start_session(self, source_session_id, text, *, request_id, title=None):
            calls.update(source_session_id=source_session_id, text=text, request_id=request_id, title=title)
            return {
                "accepted": True, "sessionId": "session-child", "sourceSessionId": source_session_id,
                "requestId": request_id, "workspaceId": "workspace-web", "cwd": str(source),
            }

    def bridge_config(**kwargs):
        calls["config"] = kwargs
        return Bridge()

    monkeypatch.setattr(cli.DshBridge, "from_config", bridge_config)
    monkeypatch.setenv("DSH_SESSION_ID", "session-origin")
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    args = argparse.Namespace(
        source_session=None, source_path=str(source), from_file=str(prompt), request_id="next-task-1", title=None,
    )
    return config, args, calls


def test_start_session_enqueues_text_without_task_or_session_database(setup, tmp_path):
    config, args, calls = setup
    before = sorted(str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*"))

    result = cli.cmd_start_session(args, config)

    assert result["session_id"] == "session-child"
    assert result["accepted"] is True
    assert result["handoff_status"] == "queued"
    assert "create" in result["note"]
    assert "text" not in result
    assert calls["source_session_id"] == "session-origin"
    assert calls["request_id"] == "next-task-1"
    assert "仅发起本说明中的独立任务。" in calls["text"]
    assert str(config.root) in calls["text"]
    assert args.source_path in calls["text"]
    assert calls["config"] == {
        "url": config.notifications.dsh_bridge_url, "token_env": "TEST_TOKEN", "timeout": 60.0,
    }
    assert sorted(str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*")) == before


def test_start_session_ignores_codex_thread_environment(setup, monkeypatch):
    config, args, calls = setup
    monkeypatch.setenv("CODEX_THREAD_ID", "unrelated-codex-thread")
    cli.cmd_start_session(args, config)
    assert calls["source_session_id"] == "session-origin"


def test_start_session_explicit_source_and_title(setup):
    config, args, calls = setup
    args.source_session = "session-explicit"
    args.title = "  后续单  "
    cli.cmd_start_session(args, config)
    assert calls["source_session_id"] == "session-explicit"
    assert calls["title"] == "后续单"


def test_start_session_requires_dsh_source_even_when_codex_is_present(setup, monkeypatch):
    config, args, calls = setup
    monkeypatch.delenv("DSH_SESSION_ID")
    monkeypatch.setenv("CODEX_THREAD_ID", "codex-only")
    with pytest.raises(SchemaError, match="DSH 源会话"):
        cli.cmd_start_session(args, config)
    assert not calls


@pytest.mark.parametrize("name,value,match", [
    ("source_session", "  ", "DSH 源会话"), ("request_id", "  ", "request-id"),
    ("source_session", "session-foo\n", "控制字符"), ("request_id", "request\x00", "控制字符"),
    ("title", "", "title"), ("title", "one\ntwo", "控制字符"),
])
def test_start_session_rejects_invalid_arguments(setup, name, value, match):
    config, args, calls = setup
    setattr(args, name, value)
    with pytest.raises(SchemaError, match=match):
        cli.cmd_start_session(args, config)
    assert not calls


@pytest.mark.parametrize("content", [b"", b" \n ", b"\xff\xfeinvalid"])
def test_start_session_rejects_empty_or_invalid_utf8(setup, content):
    config, args, calls = setup
    from pathlib import Path
    Path(args.from_file).write_bytes(content)
    with pytest.raises(SchemaError):
        cli.cmd_start_session(args, config)
    assert not calls


def test_start_session_handles_utf8_bom(setup):
    config, args, calls = setup
    from pathlib import Path
    Path(args.from_file).write_text("带 BOM 的说明", encoding="utf-8-sig")
    cli.cmd_start_session(args, config)
    assert "带 BOM 的说明" in calls["text"]
    assert "\ufeff" not in calls["text"]


@pytest.mark.parametrize("field", ["source_path", "from_file"])
def test_start_session_rejects_missing_paths(setup, tmp_path, field):
    config, args, calls = setup
    setattr(args, field, str(tmp_path / "missing"))
    with pytest.raises(SchemaError):
        cli.cmd_start_session(args, config)
    assert not calls


def test_start_session_converts_unreadable_file_error(setup, monkeypatch):
    config, args, calls = setup
    from pathlib import Path
    monkeypatch.setattr(Path, "read_text", lambda *args, **kwargs: (_ for _ in ()).throw(PermissionError()))
    with pytest.raises(SchemaError, match="无法读取"):
        cli.cmd_start_session(args, config)
    assert not calls


@pytest.mark.parametrize("common_first", [True, False])
def test_start_session_cli_json_accepts_common_flags_on_either_side(setup, monkeypatch, capsys, common_first):
    config, args, calls = setup
    monkeypatch.setattr(cli.Config, "load", lambda _root: config)
    common = ["--root", str(config.root), "--json"]
    command = ["start-session", "--from-file", args.from_file, "--source-path", args.source_path,
               "--request-id", args.request_id]
    code = cli.main(common + command if common_first else command + common)
    out = capsys.readouterr()
    assert code == 0
    payload = json.loads(out.out)
    assert payload["ok"] is True
    assert payload["session_id"] == "session-child"
    assert "仅发起" not in out.out
    assert not out.err


@pytest.mark.parametrize("missing", ["--from-file", "--source-path", "--request-id"])
def test_start_session_parser_requires_handoff_arguments(missing):
    command = ["start-session", "--from-file", "instructions.md", "--source-path", "/web", "--request-id", "next-1"]
    index = command.index(missing)
    del command[index:index + 2]
    with pytest.raises(SystemExit) as error:
        cli.build_parser().parse_args(command)
    assert error.value.code == 2


@pytest.mark.parametrize("error_class", [ExecutionError, TransportError])
def test_start_session_cli_reports_bridge_failure_without_task_creation(setup, monkeypatch, capsys, error_class):
    config, args, calls = setup
    monkeypatch.setattr(cli.Config, "load", lambda _root: config)

    class FailingBridge:
        def start_session(self, *args, **kwargs):
            raise error_class("请更新并重载 dsh-handoff-bridge 插件")

    monkeypatch.setattr(cli.DshBridge, "from_config", lambda **kwargs: FailingBridge())
    code = cli.main(["--root", str(config.root), "--json", "start-session", "--from-file", args.from_file,
                     "--source-path", args.source_path, "--request-id", args.request_id])
    payload = json.loads(capsys.readouterr().out)
    assert code == 10
    assert payload["ok"] is False
    assert "更新" in payload["message"]
    assert payload["request_id"] == args.request_id
    assert payload["source_session_id"] == "session-origin"
    assert "确认未交接前不得另建会话" in payload["note"]
    assert not (config.root / "tasks").exists()
    assert not (config.root / ".handoff-run").exists()
