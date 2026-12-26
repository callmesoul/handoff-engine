"""Frontend collaboration CLI tests using the Git-backed task store."""

from __future__ import annotations

import json

import pytest

from handoff import ids
from handoff.cli import main
from handoff.config import Config
from handoff.frontend_session import FrontendSessions
from handoff.store import TaskStore
from helpers import git, make_bare_remote, make_store_repo, make_task, repo_entry, write_config


@pytest.fixture
def setup_conversation(tmp_path, monkeypatch):
    store_dir, store_remote = make_store_repo(tmp_path)
    web_remote = make_bare_remote(tmp_path, "web", {"src/app.js": "frontend"})
    api_remote = make_bare_remote(tmp_path, "api", {"src/main.py": "backend"})
    web_dir = tmp_path / "web-checkout"
    git(tmp_path, "clone", str(web_remote), str(web_dir))
    runner_dir = tmp_path / "runner-checkout"
    git(tmp_path, "clone", str(store_remote), str(runner_dir))
    repos = [repo_entry("org/web", "frontend", web_remote), repo_entry("org/api", "backend", api_remote)]
    write_config(store_dir, repos=repos)
    write_config(runner_dir, repos=repos)
    config = Config.load(store_dir)
    task = make_task(ids.task_id(), base_sha=git(api_remote, "rev-parse", "dev"))
    TaskStore(store_dir, config).create(task)
    sessions = FrontendSessions(config.notifications.session_path(store_dir))
    sessions.register(task["id"], thread_id="session-original", workspace=web_dir, executor="dsh")
    monkeypatch.chdir(web_dir)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setenv("DSH_SESSION_ID", "session-original")
    return task["id"], store_dir, runner_dir


def run_cli(capsys, root, task_id, *args):
    code = main(["conversation", task_id, "--root", str(root), "--json", *args])
    return code, json.loads(capsys.readouterr().out)


def test_conversation_cli_submits_once_and_remote_clone_can_read_it(setup_conversation, tmp_path, capsys):
    task_id, root, reader_root = setup_conversation
    assert run_cli(capsys, reader_root, task_id) == (
        0, {"ok": True, "task_id": task_id, "count": 0, "messages": []},
    )
    body = tmp_path / "question.md"
    text = "接口空结果是 200 还是 404？\n第二行。"
    body.write_text(text, encoding="utf-8")
    args = ("--from-file", str(body), "--request-id", "question-1")
    code, submitted = run_cli(capsys, root, task_id, *args)
    assert code == 0
    assert submitted["message"]["text"] == text
    assert submitted["message"]["kind"] == "question"
    message_id = submitted["message"]["id"]
    assert ids.is_ulid(message_id)
    assert run_cli(capsys, root, task_id, *args) == (0, submitted)

    code, listed = run_cli(capsys, reader_root, task_id)
    assert code == 0 and listed["messages"] == [submitted["message"]]
    assert run_cli(capsys, reader_root, task_id, "--message", message_id) == (0, submitted)
    code, missing = run_cli(capsys, reader_root, task_id, "--message", ids.ulid())
    assert code == 4 and missing["code"] == "task_not_found"


def test_conversation_cli_rejects_non_owner_change_and_bad_utf8(setup_conversation, monkeypatch, tmp_path, capsys):
    task_id, root, unregistered_root = setup_conversation
    body = tmp_path / "question.md"
    body.write_text("接口会返回什么？", encoding="utf-8")
    args = ("--from-file", str(body), "--request-id", "question-2")
    code, unregistered = run_cli(capsys, unregistered_root, task_id, *args)
    assert code == 3 and "尚未登记" in unregistered["message"]

    with monkeypatch.context() as patch:
        patch.setenv("DSH_SESSION_ID", "session-other")
        code, wrong_thread = run_cli(capsys, root, task_id, *args)
        assert code == 3 and "仅该任务登记的原前端会话" in wrong_thread["message"]
    with monkeypatch.context() as patch:
        patch.setenv("CODEX_THREAD_ID", "session-original")
        code, wrong_executor = run_cli(capsys, root, task_id, *args)
        assert code == 3 and "仅该任务登记的原前端会话" in wrong_executor["message"]
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path / "api-seed")
        code, wrong_repo = run_cli(capsys, root, task_id, *args)
        assert code == 3 and "原前端来源仓库" in wrong_repo["message"]

    code, not_enabled = run_cli(capsys, root, task_id, *args, "--kind", "change")
    assert code == 3 and "尚未启用 change" in not_enabled["message"]
    body.write_bytes(b"\xff")
    code, invalid_utf8 = run_cli(capsys, root, task_id, *args)
    assert code == 3 and "UTF-8" in invalid_utf8["message"]
    body.write_bytes(b"z" * 16385)
    code, too_large = run_cli(capsys, root, task_id, *args)
    assert code == 3 and "16384 字节" in too_large["message"]
    assert run_cli(capsys, root, task_id)[1]["messages"] == []

    monkeypatch.delenv("DSH_SESSION_ID")
    body.write_text("终端也可在已绑定的原前端仓库发问。", encoding="utf-8")
    code, local_shell = run_cli(capsys, root, task_id, *args)
    assert code == 0 and local_shell["message"]["kind"] == "question"



def test_conversation_cli_change_requires_config_and_still_checks_owner(setup_conversation, monkeypatch, tmp_path, capsys):
    task_id, root, reader_root = setup_conversation
    base = TaskStore(root, Config.load(root)).get(task_id)
    body = tmp_path / "change.md"
    body.write_text("请提供错误响应字段的修改提案。", encoding="utf-8")
    args = ("--from-file", str(body), "--request-id", "change-1", "--kind", "change")

    code, disabled = run_cli(capsys, root, task_id, *args)
    assert code == 3 and "panel.conversation_changes: true" in disabled["message"]
    assert run_cli(capsys, reader_root, task_id)[1]["messages"] == []

    panel = root / "config/panel.yaml"
    panel.write_text('panel:\n  conversation_changes: "true"\n', encoding="utf-8")
    code, disabled = run_cli(capsys, root, task_id, *args)
    assert code == 3 and "panel.conversation_changes: true" in disabled["message"]

    panel.write_text("panel:\n  conversation_changes: true\n", encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setenv("DSH_SESSION_ID", "session-other")
        code, wrong_thread = run_cli(capsys, root, task_id, *args)
        assert code == 3 and "仅该任务登记的原前端会话" in wrong_thread["message"]
    code, submitted = run_cli(capsys, root, task_id, *args)
    assert code == 0 and submitted["message"]["kind"] == "change"
    assert submitted["message"]["status"] == "queued"
    assert submitted["message"]["reply"] is None
    assert TaskStore(root, Config.load(root)).get(task_id) == base
    assert run_cli(capsys, reader_root, task_id)[1]["messages"] == [submitted["message"]]
