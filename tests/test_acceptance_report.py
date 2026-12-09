"""Acceptance reports in synthetic repos; no live store, runner, or hosting API."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from handoff import cli, ids, schema
from handoff.codex_runner import CodexOutcome
from handoff.config import Config
from handoff.errors import ConflictError, HandoffError, SchemaError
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
    # 「有则用、无则跳过」：缺报告或旧 attempt 报告都不再阻止状态推进/验收。
    validate()

    task["result"]["report"] = {"attempt": 1, "body": "# Previous attempt"}
    validate()

    task["result"]["report"] = {"attempt": 2, "body": "# Current report"}
    validate()


@pytest.mark.parametrize("force", [False, True], ids=["normal", "forced"])
@pytest.mark.parametrize("stale", [False, True], ids=["missing", "stale"])
def test_deliver_proceeds_without_current_report(report_env, monkeypatch, stale, force):
    """「有则用、无则跳过」：缺报告或旧 attempt 报告都不再阻断，照常进入探测。"""
    env = report_env
    task = _task(env)
    if force:
        task.update(attempt=2)
    else:
        task.update(status="delivered", attempt=2)
        task["result"].update(branch="delivery", head_sha=task["target"]["base_sha"])
    task["acceptance"]["report"] = REQUIREMENT
    if stale:
        task["result"]["report"] = {"attempt": 1, "body": "# Previous attempt"}

    path = env.store.task_path(task["id"])
    path.write_text(json.dumps(task), encoding="utf-8")

    probed = {"called": False}

    def fake_fetch(self, *_args, **_kwargs):
        probed["called"] = True
        return (None, "probe reached")

    monkeypatch.setattr(cli.VersionProbe, "fetch", fake_fetch)
    # 缺报告不再在探测前抛 ConflictError；探测会被调用即证明 report gate 已放行。
    try:
        cli.cmd_deliver(SimpleNamespace(task_id=task["id"], no_push=True, force=force), env.config)
    except ConflictError as exc:
        assert "共享验收报告" not in str(exc)
    except HandoffError:
        pass
    assert probed["called"] is True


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
    # 强制/普通验收读 result.report 并写一条带报告引用的 verification.completed 审计事件。
    events = [json.loads(p.read_text(encoding="utf-8")) for p in (env.work / "events" / task["id"]).glob("*.json")]
    report_events = [e for e in events if (e.get("metadata") or {}).get("kind") == "acceptance_report"]
    assert len(report_events) == 1
    meta = report_events[0]["metadata"]
    assert meta["outcome"] == "verified"
    assert meta["report_attempt"] == current["attempt"]
    assert meta["report_body"] == body


def test_deliver_without_report_autogenerates_and_records_one(report_env, monkeypatch):
    """没有本轮共享报告时，验收流程自动生成一份写入 result.report 并记录事件。"""
    env = report_env
    task = _task(env)  # 默认 acceptance 无 report 字段
    task_id = env.store.create(task)["id"]
    codex = ReportCodex(OMITTED, files={})
    host = FakeHost(remotes={"org/api": env.backend})
    assert _worker(env, codex, host).run_once() == task_id
    current = env.store.get(task_id)
    assert current["status"] == "delivered", current.get("failure")
    assert current["result"].get("report") is None

    monkeypatch.setattr(cli.VersionProbe, "fetch", lambda *_: (task["target"]["base_sha"], None))
    assert cli.main(["--root", str(env.work), "deliver", task_id]) == 0

    verified = env.store.get(task_id)
    assert verified["status"] == "verified"
    # 验收流程自动生成并写入，绑定当前 attempt。
    report = verified["result"]["report"]
    assert report["attempt"] == verified["attempt"]
    assert report["body"].strip()
    assert "自动生成" in report["body"]

    events = [json.loads(p.read_text(encoding="utf-8")) for p in (env.work / "events" / task_id).glob("*.json")]
    report_events = [e for e in events if (e.get("metadata") or {}).get("kind") == "acceptance_report"]
    assert len(report_events) == 1
    assert report_events[0]["metadata"]["report_body"] == report["body"]


def test_stale_auto_report_is_refreshed_on_reverify(report_env, monkeypatch):
    """自动生成的报告在下次验收时必须按最新观察刷新。

    回归：报告只按 attempt 判有效，导致「报告说旧 SHA、任务单说新 SHA」，
    前端核对时被误导。
    """
    env = report_env
    task = _task(env)
    task_id = env.store.create(task)["id"]
    assert _worker(env, ReportCodex(OMITTED, files={}), FakeHost(remotes={"org/api": env.backend})).run_once() == task_id

    base = task["target"]["base_sha"]
    monkeypatch.setattr(cli.VersionProbe, "fetch", lambda *_: (base, None))
    assert cli.main(["--root", str(env.work), "deliver", task_id]) == 0

    first = env.store.get(task_id)
    first_body = first["result"]["report"]["body"]
    assert base in first_body

    # 把这份自动报告改成「上一轮」的陈旧内容（含一个不在当前事实里的 SHA），
    # 模拟报告停留在旧版本验收时的状态。
    stale_sha = "b" * 40
    stale_body = first_body.replace(base, stale_sha)

    def make_stale(t: dict) -> None:
        t["result"]["report"] = {"attempt": t["attempt"], "body": stale_body}

    env.store.update(
        task_id,
        expected_revision=first["revision"],
        mutate=make_stale,
        event_type="audit.correction_recorded",
        summary="测试：把自动报告改成陈旧内容",
    )

    assert cli.main(["--root", str(env.work), "reverify", task_id, "--reason", "重新验收"]) == 0
    assert cli.main(["--root", str(env.work), "deliver", task_id]) == 0

    refreshed = env.store.get(task_id)["result"]["report"]["body"]
    assert refreshed != stale_body, "陈旧报告必须被刷新"
    assert stale_sha not in refreshed, "旧观测 SHA 不应留在本轮报告里"
    assert base in refreshed


def test_backend_report_is_not_overwritten_when_still_current(report_env, monkeypatch):
    """后端提交且与本次验收事实一致的报告，验收流程不得覆盖。"""
    env = report_env
    task = _task(env)
    task["acceptance"]["report"] = REQUIREMENT
    task_id = env.store.create(task)["id"]
    body = "# 后端报告\n\n结论与证据见正文，版本 %s。" % task["target"]["base_sha"]
    assert _worker(env, ReportCodex(body, files={}), FakeHost(remotes={"org/api": env.backend})).run_once() == task_id

    before = env.store.get(task_id)["result"]["report"]
    monkeypatch.setattr(cli.VersionProbe, "fetch", lambda *_: (task["target"]["base_sha"], None))
    assert cli.main(["--root", str(env.work), "deliver", task_id]) == 0

    after = env.store.get(task_id)["result"]["report"]
    assert after == before, "后端报告在当前事实下必须原样保留"

    events = [json.loads(p.read_text(encoding="utf-8")) for p in (env.work / "events" / task_id).glob("*.json")]
    report_events = [e for e in events if (e.get("metadata") or {}).get("kind") == "acceptance_report"]
    assert len(report_events) == 1
    assert report_events[0]["metadata"]["report_body"] == before["body"]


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


class InvalidOutputWithReport(FakeCodex):
    """整体结果不合规（invalid_output），但本轮 JSON 里带了有效共享报告。"""

    def __init__(self, report):
        super().__init__(files={})
        self.report = report

    def run(self, worktree, prompt, *, task_id, attempt, cancel_event=None):
        result = {
            "status": "completed",
            "summary": "实现完成但结果字段不合格",
            "changed_paths": [],
            "tests": [],
            "migration_required": False,
            "risks": [],
            "notes": "",
            "report": self.report,
        }
        return CodexOutcome(
            status="invalid_output",
            result=result,
            message="结果不符合 schema（缺 commit_message）",
            run_id="run-invalid-with-report",
            thread_id="thread-invalid",
            exit_code=0,
            cli_version=self.cli_version,
            duration_seconds=0.1,
        )


def test_invalid_output_still_saves_current_attempt_report(report_env):
    """报告在 Git 交接仓里有，就按当前 attempt 保存，供验收直接使用。"""
    env = report_env
    task = _task(env)
    task["acceptance"]["report"] = REQUIREMENT
    task_id = env.store.create(task)["id"]
    body = "# 交付报告\n\n部署 SHA 与脱敏测试证据都在这里。"
    worker = Worker(env.work, env.config, WorkerOptions(worker_id="test-report"), store=env.store,
                    codex=InvalidOutputWithReport(body), host=FakeHost(remotes={"org/api": env.backend}))

    assert worker.run_once() == task_id
    current = env.store.get(task_id)
    assert current["status"] == "failed"  # 整体输出不合规，仍然失败
    assert current["result"]["report"] == {"attempt": current["attempt"], "body": body}
    # 报告已在交接仓：强制验收不再因「缺少共享验收报告」被拦住（后续部署/版本
    # 检查是否通过由真实检查决定，这里只验证 report gate 放行）。
    try:
        cli.cmd_deliver(SimpleNamespace(task_id=task_id, no_push=True, force=True), env.config)
    except (ConflictError, HandoffError) as exc:
        assert "共享验收报告" not in str(exc)


def test_invalid_output_without_report_skips_report_gate(report_env, monkeypatch):
    """没有报告就不拿，但不再阻断验收，照常走部署对齐 + 检查。"""
    env = report_env
    task = _task(env)
    task["acceptance"]["report"] = REQUIREMENT
    task_id = env.store.create(task)["id"]
    worker = Worker(env.work, env.config, WorkerOptions(worker_id="test-report"), store=env.store,
                    codex=InvalidOutputWithReport(None), host=FakeHost(remotes={"org/api": env.backend}))

    assert worker.run_once() == task_id
    current = env.store.get(task_id)
    assert current["status"] == "failed"
    assert current["result"].get("report") is None

    probed = {"called": False}

    def fake_fetch(self, *_args, **_kwargs):
        probed["called"] = True
        return (None, "probe reached")

    monkeypatch.setattr(cli.VersionProbe, "fetch", fake_fetch)
    try:
        cli.cmd_deliver(SimpleNamespace(task_id=task_id, no_push=True, force=True), env.config)
    except ConflictError as exc:
        assert "共享验收报告" not in str(exc)
    except HandoffError:
        pass
    assert probed["called"] is True
