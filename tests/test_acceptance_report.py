"""Acceptance reports in synthetic repos; no live store, runner, or hosting API."""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from handoff import acceptance_report, cli, ids, schema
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
        checks={
            "test_suites": {
                "fixture-passes": {"repo": "org/web", "argv": [sys.executable, "-c", "print('fixture ok')"]},
                "fixture-fails": {"repo": "org/web", "argv": [sys.executable, "-c", "raise SystemExit(1)"]},
            },
            "verifier": {"repo_paths": {"org/web": str(tmp_path / 'web-seed')}},
        },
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
@pytest.mark.parametrize("mode", ["default", "draft", "flag"])
def test_new_frontend_handoff_persists_report_requirement(report_env, tmp_path, capsys, creator, mode):
    env = report_env
    if creator == "cli":
        draft = _task(env)
        if mode != "default":
            draft["acceptance"]["report"] = REQUIREMENT
        if mode == "draft":
            draft["require_business_evidence"] = True
        path = tmp_path / "draft.json"
        path.write_text(json.dumps(draft), encoding="utf-8")
        args = [
            "create", "--root", str(env.work), "--json", "--from-file", str(path),
            "--source-path", str(env.frontend), "--source-thread", "synthetic-report-session", "--no-push",
        ]
        if mode == "flag":
            args.append("--require-business-evidence")
        code = cli.main(args)
        result = json.loads(capsys.readouterr().out)
        assert code == 0, result
        task_id = result["id"]
    else:
        panel = PanelService(env.work, env.config, role="frontend")
        try:
            payload = {"repo": "org/api", "title": "Report contract", "requirement": "Add a status field."}
            if mode == "draft":
                payload["report"] = REQUIREMENT
                payload["require_business_evidence"] = True
            elif mode == "flag":
                payload["require_business_evidence"] = True
            task_id = panel.create_task(payload)["id"]
        finally:
            panel.shutdown()

    current = env.store.get(task_id)
    report = current["acceptance"]["report"]
    assert isinstance(report, str) and report.strip()
    if mode == "draft" or (mode == "flag" and creator == "cli"):
        assert report == REQUIREMENT
    assert current.get("require_business_evidence", False) is (mode != "default")


def _cli_create(env, tmp_path, capsys, draft, *flags, thread="synthetic-create-session"):
    path = tmp_path / "draft.json"
    path.write_text(json.dumps(draft), encoding="utf-8")
    code = cli.main([
        "create", "--root", str(env.work), "--json", "--from-file", str(path),
        "--source-path", str(env.frontend), "--source-thread", thread, "--no-push", *flags,
    ])
    return code, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("creator", ["cli", "panel"])
def test_new_task_large_guard_and_redacted_event(report_env, tmp_path, capsys, monkeypatch, creator):
    env = report_env
    start = git(env.work, "rev-parse", "HEAD")
    reason = "A single database transaction must migrate both tables atomically."
    secret = "synthetic-opaque-openapi-value"
    monkeypatch.setenv("OPENAPI_API_KEY", secret)
    reason_with_secret = f"{reason} Reference {secret}; token=synthetic-token-value"
    draft = _task(env)
    draft["requirement"] = "x" * 12000
    # A field inside an agent-written draft doesn't substitute for the CLI flag.
    draft["confirm_split_exception"] = True
    panel = PanelService(env.work, env.config, role="frontend") if creator == "panel" else None

    def create(split_reason, confirmed):
        if panel is None:
            draft["split_exception"] = split_reason
            flags = ["--confirm-split-exception"] if confirmed is True else []
            return _cli_create(env, tmp_path, capsys, draft, *flags)
        try:
            return 0, panel.create_task({
                "repo": "org/api", "title": "Migration", "requirement": draft["requirement"],
                "split_exception": split_reason, "confirm_split_exception": confirmed,
            })
        except SchemaError as exc:
            return exc.exit_code, exc.as_dict()

    try:
        for split_reason, confirmed in [(None, False), ("ok", True), (reason, False), (reason, "true")]:
            code, result = create(split_reason, confirmed)
            assert code == SchemaError.exit_code, result
            assert any("疑似大任务" in error for error in result["errors"])
        assert git(env.work, "rev-parse", "HEAD") == start

        code, created = create(reason_with_secret, True)
        assert code == 0, created
        task_id = created["id"]
        assert "split_exception" not in env.store.get(task_id)
        event_path, = env.store.event_dir(task_id).glob("*.json")
        event = json.loads(event_path.read_text(encoding="utf-8"))
        assert event["type"] == "task.created"
        assert reason in event["metadata"]["split_exception"]
        assert secret not in event["metadata"]["split_exception"]
        assert "synthetic-token-value" not in event["metadata"]["split_exception"]
    finally:
        if panel:
            panel.shutdown()


def test_cli_requires_a_new_session_or_explicit_override(report_env, tmp_path, capsys):
    env = report_env
    first = _task(env)
    second = _task(env)
    code, result = _cli_create(env, tmp_path, capsys, first)
    assert code == 0, result
    start = git(env.work, "rev-parse", "HEAD")

    code, result = _cli_create(env, tmp_path, capsys, second)
    assert code == ConflictError.exit_code, result
    assert result["task_id"] == first["id"]
    assert "当前项目下新建会话" in result["message"]
    assert git(env.work, "rev-parse", "HEAD") == start

    code, result = _cli_create(env, tmp_path, capsys, second, "--allow-shared-session")
    assert code == 0, result
    assert result["id"] == second["id"]
    code, result = _cli_create(env, tmp_path, capsys, _task(env), thread="new-same-project-session")
    assert code == 0, result


def test_cli_can_retry_in_same_session_after_secret_preflight_failure(report_env, tmp_path, capsys, monkeypatch):
    env = report_env

    def fail_preflight(*args, **kwargs):
        raise SchemaError("synthetic preflight failure")

    with monkeypatch.context() as patch:
        patch.setattr(cli.notification, "preflight_secrets", fail_preflight)
        code, result = _cli_create(env, tmp_path, capsys, _task(env))
        assert code == SchemaError.exit_code, result
        assert result["message"] == "synthetic preflight failure"

    # A different task ID must not find a stale binding from the failed create.
    code, result = _cli_create(env, tmp_path, capsys, _task(env))
    assert code == 0, result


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
    task["require_business_evidence"] = True
    env.store.create(task)
    # 证据正文必须带**真实环境观测**：只写「status 字段已存在」这类结论不算证据
    # （见 acceptance_report.lacks_observed_evidence）。末尾换行会被 redact 去掉，
    # 所以断言用的是去空白后的同一份文本。
    body = (
        "# Status evidence\n\n"
        "POST /v1/payment/review/detail {paymentId: 86}\n"
        "status: pending\ncoverage.state: PARTIAL\nremainingAmount: 188"
    )
    codex = ReportCodex(body, files={})
    host = FakeHost(remotes={"org/api": env.backend})
    branches_before = git(env.backend, "for-each-ref", "refs/heads")

    assert _worker(env, codex, host).run_once() == task["id"]

    current = env.store.get(task["id"])
    assert current["status"] == "delivered", current.get("failure")
    assert current["result"]["report"] == {"attempt": current["attempt"], "body": body, "source": "runner"}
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
    assert meta["report_source"] == "runner"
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
    assert report["source"] == "engine"
    assert report["body"].strip()
    assert "自动生成" in report["body"]

    events = [json.loads(p.read_text(encoding="utf-8")) for p in (env.work / "events" / task_id).glob("*.json")]
    report_events = [e for e in events if (e.get("metadata") or {}).get("kind") == "acceptance_report"]
    assert len(report_events) == 1
    assert report_events[0]["metadata"]["report_body"] == report["body"]


@pytest.mark.parametrize("legacy", [False, True], ids=["stamped", "legacy"])
def test_stale_auto_report_is_refreshed_on_reverify(report_env, monkeypatch, legacy):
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
        report = t["result"]["report"]
        if legacy:
            report.pop("source")
        report["body"] = stale_body

    env.store.update(
        task_id,
        expected_revision=first["revision"],
        mutate=make_stale,
        event_type="audit.correction_recorded",
        summary="测试：把自动报告改成陈旧内容",
    )

    assert cli.main(["--root", str(env.work), "reverify", task_id, "--reason", "重新验收"]) == 0
    assert cli.main(["--root", str(env.work), "deliver", task_id]) == 0

    report = env.store.get(task_id)["result"]["report"]
    assert report["source"] == "engine"
    refreshed = report["body"]
    assert refreshed != stale_body, "陈旧报告必须被刷新"
    assert stale_sha not in refreshed, "旧观测 SHA 不应留在本轮报告里"
    assert base in refreshed


@pytest.mark.parametrize("mentions_observed", [False, True], ids=["other-sha-in-prose", "observed-sha"])
def test_backend_report_is_not_overwritten_in_current_attempt(report_env, monkeypatch, mentions_observed):
    """有明确来源的本轮报告不得因为正文提到其他 SHA 而被覆盖。"""
    env = report_env
    task = _task(env)
    task["acceptance"]["report"] = REQUIREMENT
    task_id = env.store.create(task)["id"]
    referenced_sha = task["target"]["base_sha"] if mentions_observed else "b" * 40
    body = f"# 后端报告\n\n参考构建 {referenced_sha}；样本断言通过。"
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


@pytest.mark.parametrize("case", ["missing", "engine", "stale-runner", "unattributed", "force"])
def test_green_checks_without_current_delivery_evidence_stay_deployed(report_env, monkeypatch, case):
    env = report_env
    task = _task(env)
    head = task["target"]["base_sha"]
    task["require_business_evidence"] = True
    task["acceptance"]["checks"] = [
        {"id": "fixture", "type": "test_suite", "repo": "org/web", "name": "fixture-passes", "severity": "blocking"}
    ]
    task["attempt"] = 2
    if case != "force":
        task["status"] = "delivered"
        task["result"].update(branch="delivery", head_sha=head)
    if case in {"engine", "stale-runner", "unattributed"}:
        report = {"attempt": 2, "body": "Status field passed synthetic checks"}
        if case == "engine":
            report["source"] = "engine"
        elif case == "stale-runner":
            report.update(attempt=1, source="runner")
        task["result"]["report"] = report

    tid = env.store.create(task)["id"]
    monkeypatch.setattr(cli.VersionProbe, "fetch", lambda *_: (head, None))
    monkeypatch.setattr(cli.notification, "emit_task_completed", lambda *a, **kw: pytest.fail("unexpected completion"))
    args = SimpleNamespace(task_id=tid, no_push=True, force=case.endswith("force"))
    outcome = cli.cmd_deliver(args, env.config)
    assert outcome["result"] == "awaiting_business_evidence", outcome
    assert outcome["message"] == "自动检查通过，待补证据"
    assert [c["status"] for c in outcome["checks"]] == ["passed"]
    current = env.store.get(tid)
    assert current["status"] == "deployed"
    assert current["result"]["verification_outcome"] == outcome["result"]
    assert current["result"]["checks"] == outcome["checks"]
    assert current["failure"] is None
    brief = cli._task_brief(current)
    assert brief["message"] == outcome["message"]
    if case == "unattributed":
        assert "source" not in current["result"]["report"]
    else:
        assert current["result"]["report"]["source"] == "engine"

    # Re-running (including through force) cannot turn the automatic summary into evidence.
    assert cli.cmd_deliver(args, env.config)["result"] == "awaiting_business_evidence"
    events = [json.loads(p.read_text(encoding="utf-8")) for p in env.store.event_dir(tid).glob("*.json")]
    assert not any(e["type"] == "verification.completed" for e in events)


def test_force_does_not_strand_an_unclaimed_evidence_required_task(report_env):
    env = report_env
    task = _task(env)
    task["require_business_evidence"] = True
    tid = env.store.create(task)["id"]
    with pytest.raises(ConflictError, match="必须先由交付方认领"):
        cli.cmd_deliver(SimpleNamespace(task_id=tid, no_push=True, force=True), env.config)
    assert env.store.get(tid)["status"] == "open"


@pytest.mark.parametrize("fails", [False, True], ids=["green", "blocking-regression"])
def test_submit_current_attempt_evidence_and_rerun_checks(report_env, tmp_path, monkeypatch, capsys, fails):
    env = report_env
    task = _task(env)
    head = task["target"]["base_sha"]
    task.update(status="deployed", attempt=2, require_business_evidence=True)
    task["result"].update(branch="delivery", head_sha=head, verification_outcome="awaiting_business_evidence")
    task["deployment"].update(status="deployed", target_sha=head, observed_sha=head)
    task["acceptance"]["checks"] = [{
        "id": "regression", "type": "test_suite", "repo": "org/web",
        "name": "fixture-fails" if fails else "fixture-passes", "severity": "blocking",
    }]
    tid = env.store.create(task)["id"]
    evidence_file = tmp_path / "evidence.md"
    args = ["submit-evidence", tid, "--root", str(env.work), "--from-file", str(evidence_file), "--json", "--no-push"]
    assert cli.main([*args, "--attempt", "1"]) != 0  # Reject stale attempt before reading the file.
    evidence_file.write_text("https://example.invalid/fixture?signature=secret", encoding="utf-8")
    assert cli.main([*args, "--attempt", "2"]) != 0  # A link alone is not evidence.
    assert "report" not in env.store.get(tid)["result"]
    evidence_file.write_text(
        "Fixture: sample order returned the expected status.\n"
        "POST /v1/payment/review/detail {paymentId: 86} -> status: pending, "
        "coverage.state=PARTIAL, remainingAmount: 188\n"
        "Reference: https://example.invalid/fixture?signature=synthetic-not-shared\n"
        "Authorization: Bearer synthetic-credential", encoding="utf-8",
    )
    capsys.readouterr()
    assert cli.main([*args, "--attempt", "2"]) == 0
    saved = env.store.get(tid)
    assert saved["status"] == "deployed"
    assert "verification_outcome" not in saved["result"]
    report = saved["result"]["report"]
    assert report["attempt"] == 2
    assert report["source"] == "submitted"
    assert "synthetic-" not in report["body"]
    assert "returned the expected status" in report["body"]
    events = [json.loads(p.read_text(encoding="utf-8")) for p in env.store.event_dir(tid).glob("*.json")]
    assert any(e["type"] == "verification.evidence_submitted" for e in events)

    monkeypatch.setattr(cli.VersionProbe, "fetch", lambda *_: (head, None))
    outcome = cli.cmd_deliver(SimpleNamespace(task_id=tid, no_push=True), env.config)
    assert outcome["result"] == ("failed" if fails else "verified"), outcome
    final = env.store.get(tid)
    assert "verification_outcome" not in final["result"]
    assert final["result"]["report"] == report
    if fails:
        assert final["failure"]["check_id"] == "regression"


@pytest.mark.parametrize("status", ["verified", "frontend_accepted"])
def test_task_validation_rejects_terminal_evidence_bypass(report_env, status):
    env = report_env
    task = _task(env)
    head = task["target"]["base_sha"]
    task.update(status=status, attempt=2, require_business_evidence=True)
    task["deployment"].update(status="deployed", target_sha=head, observed_sha=head)
    task["result"]["report"] = {"attempt": 2, "body": "Real text, wrong source", "source": "engine"}
    with pytest.raises(SchemaError) as error:
        schema.validate_task_full(task, env.config)
    assert any("自动摘要不算证据" in reason for reason in error.value.errors)
    task["result"]["report"]["source"] = "runner"
    schema.validate_task_full(task, env.config)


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
    assert set(shared_report) == {"attempt", "body", "source"}
    assert shared_report["source"] == "runner"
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
    assert current["result"]["report"] == {"attempt": current["attempt"], "body": body, "source": "runner"}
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


def test_structured_evidence_deliver_names_gap_and_keeps_attempt(report_env, monkeypatch, tmp_path):
    env = report_env
    task = _task(env)
    head = task["target"]["base_sha"]
    task.update(status="deployed", attempt=2, require_business_evidence=True)
    task["result"].update(branch="delivery", head_sha=head)
    task["deployment"].update(status="deployed", target_sha=head, observed_sha=head)
    task["acceptance"]["evidence_scenarios"] = {
        "denied": {"expected": 403},
        "legacy": {"expected": 200, "required": False},
    }
    tid = env.store.create(task)["id"]
    evidence_file = tmp_path / "structured.md"
    evidence_args = SimpleNamespace(task_id=tid, attempt=2, from_file=str(evidence_file), no_push=True, actor=None)
    args = SimpleNamespace(task_id=tid, no_push=True)
    monkeypatch.setattr(cli.VersionProbe, "fetch", lambda *_: (head, None))

    for actuals, expected_outcome, expected_gap in [
        ({}, "awaiting_business_evidence", "必验场景未提交实测值：denied"),
        ({"denied": 403}, "verified", None),
    ]:
        evidence_file.write_text("```handoff-evidence\n" + json.dumps({
            "observed_sha": head, "scenarios": actuals,
        }) + "\n```\n## 未覆盖项\n可选旧入口尚未执行", encoding="utf-8")
        assert cli.cmd_submit_evidence(evidence_args, env.config)["attempt"] == 2
        result = cli.cmd_deliver(args, env.config)
        assert result["result"] == expected_outcome, result
        assert result.get("evidence_gap") == expected_gap
        assert env.store.get(tid)["attempt"] == 2


@pytest.mark.parametrize(("require", "case_required", "expected"), [
    (False, True, "需要启用 require_business_evidence"),
    (True, False, "至少需要一个必验场景"),
])
def test_named_scenarios_require_the_gate_and_a_required_case(report_env, require, case_required, expected):
    env = report_env
    task = _task(env)
    task["require_business_evidence"] = require
    task["acceptance"]["evidence_scenarios"] = {"denied": {"expected": 403, "required": case_required}}
    with pytest.raises(SchemaError) as exc:
        schema.validate_task_full(task, env.config)
    assert any(expected in reason for reason in exc.value.errors)


def test_structured_contract_cannot_enter_verified_using_legacy_prose(report_env):
    env = report_env
    task = _task(env)
    head = task["target"]["base_sha"]
    task.update(status="verified", attempt=2, require_business_evidence=True)
    task["deployment"].update(status="deployed", target_sha=head, observed_sha=head)
    task["acceptance"]["evidence_scenarios"] = {"denied": {"expected": 403}}
    task["result"]["report"] = {"attempt": 2, "body": "预期 HTTP 403。实际 HTTP 403。", "source": "runner"}
    with pytest.raises(SchemaError) as exc:
        schema.validate_task_full(task, env.config)
    assert any("需要一份完整的 handoff-evidence" in reason for reason in exc.value.errors)


def _assigned_task(env):
    task = _task(env)
    head = task["target"]["base_sha"]
    task.update(status="deployed", attempt=2, require_business_evidence=True)
    task["result"].update(branch="delivery", head_sha=head, verification_outcome="awaiting_business_evidence")
    task["deployment"].update(status="deployed", target_sha=head, observed_sha=head)
    task["acceptance"]["checks"] = [{
        "id": "regression", "type": "test_suite", "repo": "org/web",
        "name": "fixture-passes", "severity": "blocking",
    }]
    task["acceptance"]["evidence_scenarios"] = {
        "backend-ledger": {"expected": "posted", "owner": "backend"},
        "frontend-result": {"expected": "visible", "owner": "frontend", "depends_on": ["backend-ledger"]},
        "frontend-direct": {"expected": True, "owner": "frontend", "depends_on": []},
    }
    return task, head


def _evidence(body, head, actuals):
    return body + "\n\n```handoff-evidence\n" + json.dumps(
        {"observed_sha": head, "scenarios": actuals}, ensure_ascii=False
    ) + "\n```\n"


def test_role_evidence_merges_without_overwrite_and_requests_only_ready_pending(report_env, tmp_path, monkeypatch, capsys):
    env = report_env
    task, head = _assigned_task(env)
    tid = env.store.create(task)["id"]
    requests = []

    def emit(root, cfg, task, commit, ids):
        requests.append(list(ids))
        return {"status": "disabled", "reason": "no_completion_url"}

    monkeypatch.setattr(cli.notification, "emit_frontend_evidence_requested", emit)
    monkeypatch.setattr(cli.VersionProbe, "fetch", lambda *_: (head, None))

    first = cli.cmd_deliver(SimpleNamespace(task_id=tid, no_push=True), env.config)
    assert first["result"] == "awaiting_business_evidence"
    assert "本轮没有交付方提交的证据报告" in first["evidence_gap"]
    assert requests == [["frontend-direct"]]
    assert first["frontend_evidence_request"]["status"] == "disabled"

    evidence_file = tmp_path / "role-evidence.md"
    # Independent frontend evidence may be submitted first, but its own submission
    # must not send a second request back into the same conversation.
    evidence_file.write_text(_evidence("独立页面场景已实测。", head, {"frontend-direct": True}), encoding="utf-8")
    assert cli.main([
        "submit-evidence", tid, "--root", str(env.work), "--json", "--no-push",
        "--attempt", "2", "--role", "frontend", "--from-file", str(evidence_file),
    ]) == 0
    frontend_submit = json.loads(capsys.readouterr().out)
    assert frontend_submit["evidence_roles"] == ["frontend"]
    assert len(requests) == 1
    partial = env.store.get(tid)
    assert "verification_outcome" not in partial["result"]
    assert set(partial["result"]["report"]["contributions"]) == {"frontend"}

    evidence_file.write_text(_evidence("后端流水已实测。", head, {"backend-ledger": "posted"}), encoding="utf-8")
    assert cli.main([
        "submit-evidence", tid, "--root", str(env.work), "--json", "--no-push",
        "--attempt", "2", "--role", "backend", "--from-file", str(evidence_file),
    ]) == 0
    backend_submit = json.loads(capsys.readouterr().out)
    assert backend_submit["evidence_roles"] == ["backend", "frontend"]
    assert requests == [["frontend-direct"], ["frontend-result"]]
    merged = env.store.get(tid)["result"]["report"]
    assert set(merged["contributions"]) == {"backend", "frontend"}
    assert "独立页面场景已实测" in merged["contributions"]["frontend"]["body"]

    # Dependent frontend evidence is accepted only after the matching backend fact,
    # and a second deliver rechecks both roles and can reach verified.
    evidence_file.write_text(_evidence("依赖就绪后页面已实测。", head, {"frontend-result": "visible"}), encoding="utf-8")
    assert cli.main([
        "submit-evidence", tid, "--root", str(env.work), "--json", "--no-push",
        "--attempt", "2", "--role", "frontend", "--from-file", str(evidence_file),
    ]) == 0
    capsys.readouterr()
    final_submit = env.store.get(tid)["result"]["report"]
    assert set(final_submit["contributions"]) == {"backend", "frontend"}
    assert "后端流水已实测" in final_submit["contributions"]["backend"]["body"]
    again = cli.cmd_deliver(SimpleNamespace(task_id=tid, no_push=True), env.config)
    assert again["result"] == "verified", again
    assert env.store.get(tid)["status"] == "verified"
    assert len(requests) == 2


def test_frontend_mismatch_is_diagnosed_without_requesting_its_evidence_again(
    report_env, tmp_path, monkeypatch, capsys,
):
    env = report_env
    task, head = _assigned_task(env)
    tid = env.store.create(task)["id"]
    requests = []

    def emit(root, cfg, task, commit, ids):
        requests.append(list(ids))
        return {"status": "disabled", "reason": "no_completion_url"}

    monkeypatch.setattr(cli.notification, "emit_frontend_evidence_requested", emit)
    monkeypatch.setattr(cli.VersionProbe, "fetch", lambda *_: (head, None))
    evidence_file = tmp_path / "role-evidence.md"

    evidence_file.write_text(_evidence("页面独立项实测失败。", head, {"frontend-direct": False}), encoding="utf-8")
    assert cli.main([
        "submit-evidence", tid, "--root", str(env.work), "--json", "--no-push",
        "--attempt", "2", "--role", "frontend", "--from-file", str(evidence_file),
    ]) == 0
    capsys.readouterr()
    # The frontend's own observation is stored for the gate but does not wake
    # the same session with a request to collect it again.
    assert requests == []
    evidence_file.write_text(_evidence("后端流水已实测。", head, {"backend-ledger": "posted"}), encoding="utf-8")
    assert cli.main([
        "submit-evidence", tid, "--root", str(env.work), "--json", "--no-push",
        "--attempt", "2", "--role", "backend", "--from-file", str(evidence_file),
    ]) == 0
    capsys.readouterr()
    assert requests == [["frontend-result"]]
    saved = env.store.get(tid)
    assert acceptance_report.ready_frontend_scenario_ids(saved, head) == ["frontend-direct", "frontend-result"]
    assert acceptance_report.pending_frontend_scenario_ids(saved, head) == ["frontend-result"]
    gap = acceptance_report.missing_evidence_reason(saved, observed_sha=head)
    assert "前端必验场景实测值与预期不符：frontend-direct" in gap
    assert "前端必验场景未提交实测值：frontend-result" in gap

    # A later deliver still diagnoses the mismatch, while only the truly
    # unobserved ready scenario is eligible for the persistent request event.
    deferred = cli.cmd_deliver(SimpleNamespace(task_id=tid, no_push=True), env.config)
    assert deferred["result"] == "awaiting_business_evidence"
    assert requests == [["frontend-result"], ["frontend-result"]]
    assert "前端必验场景实测值与预期不符：frontend-direct" in deferred["evidence_gap"]
    assert env.store.get(tid)["status"] == "deployed"


def test_mismatching_backend_evidence_blocks_frontend_dependency(report_env, tmp_path, monkeypatch, capsys):
    env = report_env
    task, head = _assigned_task(env)
    tid = env.store.create(task)["id"]
    evidence_file = tmp_path / "mismatch.md"
    evidence_file.write_text(_evidence("后端结果不符。", head, {"backend-ledger": "pending"}), encoding="utf-8")
    assert cli.main([
        "submit-evidence", tid, "--root", str(env.work), "--json", "--no-push",
        "--attempt", "2", "--role", "backend", "--from-file", str(evidence_file),
    ]) == 0
    capsys.readouterr()
    saved = env.store.get(tid)
    assert saved["result"]["report"]["contributions"]["backend"]["observed_sha"] == head
    assert acceptance_report.pending_frontend_scenario_ids(saved, head) == ["frontend-direct"]
    assert acceptance_report.ready_frontend_scenario_ids(saved, head) == ["frontend-direct"]
    gap = acceptance_report.missing_evidence_reason(saved, observed_sha=head)
    assert "后端必验场景实测值与预期不符" in gap
    assert "frontend-result" in gap and "后端实测不符" in gap

    evidence_file.write_text(_evidence("尚不能测依赖场景。", head, {"frontend-result": "visible"}), encoding="utf-8")
    assert cli.main([
        "submit-evidence", tid, "--root", str(env.work), "--json", "--no-push",
        "--attempt", "2", "--role", "frontend", "--from-file", str(evidence_file),
    ]) == 3
    error = json.loads(capsys.readouterr().out)
    assert "后端依赖未满足" in str(error)
    assert "frontend-result" not in env.store.get(tid)["result"]["report"]["contributions"].get("frontend", {}).get("body", "")
    assert env.store.get(tid)["status"] == "deployed"
