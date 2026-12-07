"""Acceptance reports in synthetic repos; no live store, runner, or hosting API."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from handoff import cli, ids, schema
from handoff.config import Config
from handoff.errors import ConflictError, SchemaError
from handoff.panel.service import PanelService
from handoff.store import TaskStore
from handoff.worker import Worker, WorkerOptions
from helpers import (
    FakeCodex,
    FakeHost,
    git,
    make_bare_remote,
    make_store_repo,
    make_task,
    repo_entry,
    write_config,
)


REQUIREMENT = "List the inputs and expected results for the new status field."
OMITTED = object()


@pytest.fixture
def report_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "report test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "report-test@example.com")

    work, shared = make_store_repo(tmp_path)
    frontend = make_bare_remote(tmp_path, "web", {"README.md": "# Fake frontend\n"})
    backend = make_bare_remote(tmp_path, "api", {"src/orders/Order.java": "class Order {}\n"})
    write_config(
        work,
        repos=[repo_entry("org/api", "backend", backend), repo_entry("org/web", "frontend", frontend)],
        checks={"verifier": {"repo_paths": {"org/web": str(frontend)}}},
    )
    config = Config.load(work)
    return SimpleNamespace(
        work=work,
        shared=shared,
        frontend=frontend,
        backend=backend,
        config=config,
        store=TaskStore(work, config),
    )


def _task(env):
    return make_task(ids.task_id(), base_sha=git(env.backend, "rev-parse", "dev"))


@pytest.mark.parametrize("creator", ["cli", "panel"])
@pytest.mark.parametrize("explicit", [False, True], ids=["default", "explicit"])
def test_new_frontend_handoff_persists_report_requirement(report_env, tmp_path, capsys, creator, explicit):
    env = report_env
    if creator == "cli":
        draft = _task(env)
        if explicit:
            draft["acceptance"]["report"] = REQUIREMENT
        path = tmp_path / "draft.json"
        path.write_text(json.dumps(draft), encoding="utf-8")
        args = [
            "create", "--root", str(env.work), "--json", "--from-file", str(path),
            "--source-path", str(env.frontend), "--source-thread", "synthetic-report-session", "--no-push",
        ]
        code = cli.main(args)
        result = json.loads(capsys.readouterr().out)
        assert code == 0, result
        task_id = result["id"]
    else:
        panel = PanelService(env.work, env.config, role="frontend")
        try:
            payload = {"repo": "org/api", "title": "Report contract", "requirement": "Add a status field."}
            if explicit:
                payload["report"] = REQUIREMENT
            task_id = panel.create_task(payload)["id"]
        finally:
            panel.shutdown()

    current = env.store.get(task_id)
    report = current["acceptance"]["report"]
    assert isinstance(report, str) and report.strip()
    if explicit:
        assert report == REQUIREMENT


@pytest.mark.parametrize("status", ["delivered", "verifying"])
def test_report_requirement_gates_delivery_but_legacy_snapshot_is_compatible(report_env, status):
    task = _task(report_env)
    head = task["target"]["base_sha"]
    task.update(status=status, attempt=2)
    task["result"].update(branch="delivery", head_sha=head)
    if status == "verifying":
        task["deployment"].update(status="deployed", target_sha=head, observed_sha=head)

    def validate():
        schema.validate_task_full(task, report_env.config)

    validate()  # Historic snapshot: neither report field exists.
    task["acceptance"]["report"] = REQUIREMENT
    with pytest.raises(SchemaError) as missing:
        validate()
    assert any("report" in error for error in missing.value.errors)

    task["result"]["report"] = {"attempt": 1, "body": "# Previous attempt"}
    with pytest.raises(SchemaError) as stale:
        validate()
    assert any("report" in error for error in stale.value.errors)

    task["result"]["report"] = {"attempt": 2, "body": "# Current report"}
    validate()


@pytest.mark.parametrize("force", [False, True], ids=["normal", "forced"])
@pytest.mark.parametrize("stale", [False, True], ids=["missing", "stale"])
def test_deliver_rejects_bad_snapshot_before_probing(report_env, monkeypatch, stale, force):
    env = report_env
    task = _task(env)
    if force:
        # Force would otherwise seed deployment from the environment, with no deliverable yet.
        task.update(attempt=2)
    else:
        task.update(status="delivered", attempt=2)
        task["result"].update(branch="delivery", head_sha=task["target"]["base_sha"])
    task["acceptance"]["report"] = REQUIREMENT
    if stale:
        task["result"]["report"] = {"attempt": 1, "body": "# Previous attempt"}

    # Model a snapshot already on disk, bypassing the normal write-time schema gate.
    path = env.store.task_path(task["id"])
    path.write_text(json.dumps(task), encoding="utf-8")

    def unexpected_probe(*args, **kwargs):
        pytest.fail("deliver must refuse the snapshot before probing the environment")

    monkeypatch.setattr(cli, "configured_probe_client", unexpected_probe)
    monkeypatch.setattr(cli.VersionProbe, "fetch", unexpected_probe)
    with pytest.raises(ConflictError):
        cli.cmd_deliver(SimpleNamespace(task_id=task["id"], no_push=True, force=force), env.config)

    assert env.store.peek(task["id"]) == task


class ReportCodex(FakeCodex):
    def __init__(self, report, *, files=None):
        super().__init__(files=files)
        self.report = report

    def run(self, *args, **kwargs):
        outcome = super().run(*args, **kwargs)
        if self.report is not OMITTED:
            outcome.result["report"] = self.report
        return outcome


def _worker(env, codex, host):
    return Worker(env.work, env.config, WorkerOptions(worker_id="test-report"), store=env.store, codex=codex, host=host)


@pytest.mark.parametrize(
    "report",
    [
        OMITTED,
        None,
        " \t\n",
        "https://example.invalid/report.md",
        "[See report](https://example.invalid/report.md)",
        "详见 `docs/REPORT.md`。",
        "Cookie: session=synthetic-value",
    ],
    ids=["missing", "null", "blank", "bare-link-only", "markdown-link-only", "path-only", "redacted-empty"],
)
def test_required_report_gates_worker_before_push_or_pr(report_env, report):
    env = report_env
    task = _task(env)
    task["acceptance"]["report"] = REQUIREMENT
    env.store.create(task)
    codex = ReportCodex(report)  # Produces a valid in-scope code change in all cases.
    host = FakeHost(remotes={"org/api": env.backend})
    branches_before = git(env.backend, "for-each-ref", "refs/heads")

    assert _worker(env, codex, host).run_once() == task["id"]

    current = env.store.get(task["id"])
    assert len(codex.calls) == 1
    assert current["status"] == "failed"
    assert current["failure"]["stage"] == "gate"
    assert git(env.backend, "for-each-ref", "refs/heads") == branches_before
    assert not host.prs


def test_no_change_delivery_persists_shared_report_without_push_or_pr(report_env, monkeypatch):
    env = report_env
    task = _task(env)
    task["acceptance"]["report"] = REQUIREMENT
    env.store.create(task)
    body = "# Status evidence\n\nThe status field is already present in the baseline."
    codex = ReportCodex(body, files={})
    host = FakeHost(remotes={"org/api": env.backend})
    branches_before = git(env.backend, "for-each-ref", "refs/heads")

    assert _worker(env, codex, host).run_once() == task["id"]

    current = env.store.get(task["id"])
    assert current["status"] == "delivered", current.get("failure")
    assert current["result"]["report"] == {"attempt": current["attempt"], "body": body}
    assert current["deployment"]["target_sha"] == task["target"]["base_sha"]
    assert current["result"]["changed_paths"] == []
    assert git(env.backend, "for-each-ref", "refs/heads") == branches_before
    assert not host.prs

    # Deployment alignment and automatic verification must preserve the exact report.
    monkeypatch.setattr(cli.VersionProbe, "fetch", lambda *_: (task["target"]["base_sha"], None))
    assert cli.main(["--root", str(env.work), "deliver", task["id"]]) == 0
    verified = env.store.get(task["id"])
    assert verified["status"] == "verified"
    assert verified["result"]["report"] == current["result"]["report"]


def test_current_report_is_redacted_and_readable_from_another_checkout(report_env, tmp_path, capsys):
    env = report_env
    task = _task(env)
    task["acceptance"]["report"] = REQUIREMENT
    task["attempt"] = 2
    task["result"]["report"] = {"attempt": 1, "body": "Previous attempt only"}
    task_id = env.store.create(task)["id"]

    # Clone before worker delivery so the CLI must read the latest shared snapshot.
    reader = tmp_path / "reader"
    git(tmp_path, "clone", str(env.shared), str(reader))
    write_config(
        reader,
        repos=[repo_entry("org/api", "backend", env.backend), repo_entry("org/web", "frontend", env.frontend)],
    )
    args = ["report", task_id, "--root", str(reader)]
    assert cli.main([*args, "--json"]) != 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["ok"] is False
    assert "Previous attempt only" not in captured.out + captured.err

    secret = "synthetic-secret-987654321"
    markdown = "# Status evidence\n\n- Status field returned as expected."
    signed_url = "https://example.invalid/evidence?signature=synthetic-signature#private"
    codex = ReportCodex(f"{markdown}\nReference: {signed_url}\nAuthorization: Bearer {secret}")
    host = FakeHost(remotes={"org/api": env.backend})
    assert _worker(env, codex, host).run_once() == task_id
    capsys.readouterr()

    current = env.store.get(task_id)
    assert current["status"] == "awaiting_merge", current.get("failure")
    shared_report = current["result"]["report"]
    assert set(shared_report) == {"attempt", "body"}
    assert type(shared_report["attempt"]) is int
    assert shared_report["attempt"] == current["attempt"] == codex.calls[0]["attempt"] == 3
    assert markdown in shared_report["body"]
    assert secret not in shared_report["body"]
    assert "Reference: https://example.invalid/evidence\n" in shared_report["body"]
    assert "synthetic-signature" not in shared_report["body"]

    code = cli.main([*args, "--json"])
    output = json.loads(capsys.readouterr().out)
    assert code == 0, output
    assert (output["id"], output["attempt"], output["body"]) == (task_id, 3, shared_report["body"])

    assert cli.main(args) == 0
    assert shared_report["body"] in capsys.readouterr().out
