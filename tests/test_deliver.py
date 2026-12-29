"""deliver 全链路：合并 → 部署对齐 → 结构化验收 → verified。"""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from handoff import ids, schema
from handoff.cli import cmd_deliver, main as cli_main
from handoff.config import Config
from handoff.deploy import CommitAncestry, VersionProbe
from handoff.deployment_evidence import EVENT_TYPE, evidence_fields, has_deployment_evidence, refresh_deployment_evidence
from handoff.errors import ConflictError, TransitionError
from handoff.store import Actor, TaskStore
from handoff.verifier import CheckFailure, CheckResult, Verifier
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

MERGE_SHA = "b" * 40
DEPLOYED_SHA = "c" * 40


def _make_deployed_task(tmp_path, checks, *, with_proof=True):
    work, _bare = make_store_repo(tmp_path)
    backend = make_bare_remote(tmp_path, "acceptance-api", {"src/orders/Order.java": "class Order {}\n"})
    write_config(
        work,
        repos=[repo_entry("org/api", "backend", backend), repo_entry("org/web", "frontend", backend)],
        environments=[
            {
                "name": "dev",
                "url": "https://acceptance.example.invalid",
                "version_path": "/version",
                "shared": False,
                "concurrency_group": "deploy-dev",
            }
        ],
    )
    config = Config.load(work)
    store = TaskStore(work, config, actor=Actor("worker", "test"))
    task = make_task(
        ids.task_id(),
        base_sha=git(backend, "rev-parse", "dev"),
        checks=checks,
    )
    task["status"] = "deployed"
    task["result"]["merge_sha"] = MERGE_SHA
    task["deployment"].update(
        {
            "status": "deployed",
            "target_sha": MERGE_SHA,
            "observed_sha": DEPLOYED_SHA,
            "url": "https://acceptance.example.invalid",
            "updated_at": "2026-11-05T00:00:00Z",
        }
    )
    store.create(task)
    if with_proof:
        assert store.record_observation(
            task["id"], event_type=EVENT_TYPE, summary="测试部署证据", actor=Actor("worker", "test"),
            metadata=evidence_fields(task, config.env("dev"), DEPLOYED_SHA), current=lambda _task: True,
        )
    return work, config, store, task


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path == "/version":
            body = json.dumps({"sha": DEPLOYED_SHA, "build_id": "42", "environment": "dev"}).encode()
        elif self.path.startswith("/api/orders"):
            body = json.dumps({"items": [{"id": 1, "status": "OPEN"}]}).encode()
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_deliver_end_to_end_accepts_newer_stable_dev_version(tmp_path, monkeypatch):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    env_url = f"http://127.0.0.1:{httpd.server_address[1]}"

    try:
        work, _bare = make_store_repo(tmp_path)
        backend = make_bare_remote(tmp_path, "api", {"src/orders/Order.java": "class Order {}\n"})
        write_config(
            work,
            repos=[repo_entry("org/api", "backend", backend), repo_entry("org/web", "frontend", backend)],
            environments=[
                {
                    "name": "dev",
                    "url": env_url,
                    "version_path": "/version",
                    "shared": False,
                    "concurrency_group": "deploy-dev",
                }
            ],
        )
        config = Config.load(work)
        store = TaskStore(work, config, actor=Actor("worker", "w1"))
        checks = [
            {
                "id": "orders",
                "type": "http",
                "method": "GET",
                "url": "{base_url}/api/orders?page=1",
                "expect_status": 200,
                "expect_jsonpath": [{"path": "$.items[0].status", "equals": "OPEN"}],
            }
        ]
        task = make_task(
            ids.task_id(),
            base_sha=git(backend, "rev-parse", "dev"),
            checks=checks,
        )
        store.create(task)

        worker = Worker(
            work,
            config,
            WorkerOptions(worker_id="w1", lease_seconds=900, auto_merge=True, heartbeat_interval_seconds=9999),
            store=store,
            codex=FakeCodex({"src/orders/Status.java": "enum Status { OPEN }\n"}),
            host=FakeHost(merged=True, remotes={"org/api": backend}),
            logger=lambda _m: None,
        )
        worker.run_once()
        merged = store.get(task["id"])
        assert merged["status"] == "merged"
        assert merged["deployment"]["target_sha"] == MERGE_SHA

        monkeypatch.setattr(
            CommitAncestry,
            "contains",
            lambda _self, target, observed: (target == MERGE_SHA and observed == DEPLOYED_SHA, None),
        )

        code = cli_main(["--root", str(work), "deliver", task["id"]])
        assert code == 0

        final = store.get(task["id"])
        assert final["status"] == "verified"
        assert final["deployment"]["target_sha"] == MERGE_SHA
        assert final["deployment"]["observed_sha"] == DEPLOYED_SHA
        assert final["result"]["checks"][0]["id"] == "orders"
        assert final["result"]["checks"][0]["status"] == "passed"
        assert schema.errors_for("task", final) == []

        events = [json.loads(p.read_text(encoding="utf-8")) for p in (work / "events" / task["id"]).glob("*.json")]
        types = {e["type"] for e in events}
        assert "verification.completed" in types
    finally:
        httpd.shutdown()


def test_warning_only_verification_is_verified_with_warning_details(tmp_path, monkeypatch):
    check = {
        "id": "advisory",
        "type": "http",
        "method": "GET",
        "url": "{base_url}/advisory",
        "expect_status": 200,
        "severity": "warning",
    }
    work, _config, store, task = _make_deployed_task(tmp_path, [check])
    result = CheckResult(
        id="advisory",
        status="failed",
        started_at="2026-11-05T00:00:00Z",
        output="HTTP 404",
        observed_sha=DEPLOYED_SHA,
        severity="warning",
        failure=CheckFailure(
            category="assertion",
            message="HTTP 404",
            expected="HTTP 200",
            actual="HTTP 404",
            remediation="review advisory",
        ),
    )
    monkeypatch.setattr(VersionProbe, "fetch", lambda _self, _env: (DEPLOYED_SHA, None))
    monkeypatch.setattr(Verifier, "run", lambda _self, _task, **_kwargs: [result])

    assert cli_main(["--root", str(work), "deliver", task["id"]]) == 0
    final = store.get(task["id"])
    assert final["status"] == "verified"
    assert final["failure"] is None
    assert final["result"]["checks"][0]["status"] == "failed"
    assert final["result"]["checks"][0]["severity"] == "warning"
    events = [json.loads(p.read_text(encoding="utf-8")) for p in (work / "events" / task["id"]).glob("*.json")]
    assert any("1 项警告" in event["summary"] for event in events)


def test_environment_only_verification_is_deferred_not_failed(tmp_path, monkeypatch):
    check = {
        "id": "health",
        "type": "http",
        "method": "GET",
        "url": "{base_url}/health",
        "expect_status": 200,
    }
    work, _config, store, task = _make_deployed_task(tmp_path, [check])
    result = CheckResult(
        id="health",
        status="error",
        started_at="2026-11-05T00:00:00Z",
        output="network timeout",
        observed_sha=DEPLOYED_SHA,
        failure=CheckFailure(
            category="environment",
            message="network timeout",
            remediation="retry later",
            retryable=True,
        ),
    )
    monkeypatch.setattr(VersionProbe, "fetch", lambda _self, _env: (DEPLOYED_SHA, None))
    monkeypatch.setattr(Verifier, "run", lambda _self, _task, **_kwargs: [result])

    assert cli_main(["--root", str(work), "deliver", task["id"]]) == 0
    final = store.get(task["id"])
    assert final["status"] == "deployed"
    assert final["failure"]["category"] == "environment"
    assert final["failure"]["retryable"] is True
    assert final["result"]["checks"][0]["status"] == "error"
    events = [json.loads(p.read_text(encoding="utf-8")) for p in (work / "events" / task["id"]).glob("*.json")]
    assert any(event["type"] == "verification.deferred" for event in events)
    assert not any(event["type"] == "verification.completed" for event in events)


def test_repairable_assertion_failure_still_fails_with_structure(tmp_path, monkeypatch):
    check = {
        "id": "contract",
        "type": "http",
        "method": "GET",
        "url": "{base_url}/contract",
        "expect_status": 200,
        "severity": "repairable",
    }
    work, _config, store, task = _make_deployed_task(tmp_path, [check])
    result = CheckResult(
        id="contract",
        status="failed",
        started_at="2026-11-05T00:00:00Z",
        output="HTTP 409",
        observed_sha=DEPLOYED_SHA,
        severity="repairable",
        failure=CheckFailure(
            category="assertion",
            message="HTTP 409",
            expected="HTTP 200",
            actual="HTTP 409",
            remediation="fix contract",
        ),
    )
    monkeypatch.setattr(VersionProbe, "fetch", lambda _self, _env: (DEPLOYED_SHA, None))
    monkeypatch.setattr(Verifier, "run", lambda _self, _task, **_kwargs: [result])

    assert cli_main(["--root", str(work), "deliver", task["id"]]) == 0
    final = store.get(task["id"])
    assert final["status"] == "failed"
    assert final["failure"]["severity"] == "repairable"
    assert final["failure"]["category"] == "assertion"
    assert final["failure"]["expected"] == "HTTP 200"
    assert final["failure"]["actual"] == "HTTP 409"


def test_product_failure_wins_over_environment_failure_in_same_run(tmp_path, monkeypatch):
    checks = [
        {
            "id": "network",
            "type": "http",
            "method": "GET",
            "url": "{base_url}/health",
            "expect_status": 200,
        },
        {
            "id": "contract",
            "type": "http",
            "method": "GET",
            "url": "{base_url}/contract",
            "expect_status": 200,
        },
    ]
    work, _config, store, task = _make_deployed_task(tmp_path, checks)
    results = [
        CheckResult(
            id="network",
            status="error",
            started_at="2026-11-05T00:00:00Z",
            failure=CheckFailure(category="environment", message="timeout", retryable=True),
        ),
        CheckResult(
            id="contract",
            status="failed",
            started_at="2026-11-05T00:00:00Z",
            failure=CheckFailure(category="assertion", message="contract mismatch"),
        ),
    ]
    monkeypatch.setattr(VersionProbe, "fetch", lambda _self, _env: (DEPLOYED_SHA, None))
    monkeypatch.setattr(Verifier, "run", lambda _self, _task, **_kwargs: results)

    assert cli_main(["--root", str(work), "deliver", task["id"]]) == 0
    final = store.get(task["id"])
    assert final["status"] == "failed"
    assert final["failure"]["check_id"] == "contract"
    assert final["failure"]["category"] == "assertion"


def test_sha_drift_during_verification_returns_to_deployed(tmp_path, monkeypatch):
    work, _config, store, task = _make_deployed_task(tmp_path, [])
    observations = iter([(DEPLOYED_SHA, None), ("d" * 40, None)])
    monkeypatch.setattr(VersionProbe, "fetch", lambda _self, _env: next(observations))
    monkeypatch.setattr(Verifier, "run", lambda _self, _task, **_kwargs: [])

    assert cli_main(["--root", str(work), "deliver", task["id"]]) == 0
    final = store.get(task["id"])
    assert final["status"] == "deployed"
    assert final["failure"]["category"] == "environment"
    assert final["failure"]["expected"] == DEPLOYED_SHA
    assert final["failure"]["actual"] == "d" * 40
    assert final["deployment"]["observed_sha"] == DEPLOYED_SHA

    monkeypatch.setattr(VersionProbe, "fetch", lambda *_: ("d" * 40, None))
    monkeypatch.setattr(CommitAncestry, "contains", lambda *_: (False, "private repo not readable"))
    result = cmd_deliver(SimpleNamespace(task_id=task["id"], no_push=False), _config)
    assert result["result"] == "environment_drift"
    assert store.get(task["id"])["deployment"]["observed_sha"] == DEPLOYED_SHA


def test_final_probe_failure_preserves_last_proven_deployment_sha(tmp_path, monkeypatch):
    work, _config, store, task = _make_deployed_task(tmp_path, [])
    observations = iter([(DEPLOYED_SHA, None), (None, "version endpoint timeout")])
    monkeypatch.setattr(VersionProbe, "fetch", lambda _self, _env: next(observations))
    monkeypatch.setattr(Verifier, "run", lambda _self, _task, **_kwargs: [])

    assert cli_main(["--root", str(work), "deliver", task["id"]]) == 0
    final = store.get(task["id"])
    assert final["status"] == "deployed"
    assert final["deployment"]["observed_sha"] == DEPLOYED_SHA
    assert final["failure"]["category"] == "environment"
    assert "version endpoint timeout" in final["failure"]["actual"]
    assert schema.errors_for("task", final) == []


def test_deployment_snapshot_alone_is_not_ancestry_evidence(tmp_path, monkeypatch):
    _work, config, store, task = _make_deployed_task(tmp_path, [], with_proof=False)
    monkeypatch.setattr(VersionProbe, "fetch", lambda *_: (DEPLOYED_SHA, None))
    monkeypatch.setattr(CommitAncestry, "contains", lambda *_: (False, "private repo not readable"))

    result = cmd_deliver(SimpleNamespace(task_id=task["id"], no_push=False), config)
    assert result["result"] == "environment_drift"
    assert store.get(task["id"])["status"] == "deployed"


def test_deployment_proof_is_bound_to_attempt_target_repo_and_version_endpoint(tmp_path):
    _work, config, store, task = _make_deployed_task(tmp_path, [])
    env = config.env("dev")
    assert has_deployment_evidence(store, task, env, DEPLOYED_SHA)
    assert not has_deployment_evidence(store, task, env, "d" * 40)
    assert not has_deployment_evidence(store, task, replace(env, version_path="/other/version"), DEPLOYED_SHA)
    assert not has_deployment_evidence(store, task, replace(env, name="other"), DEPLOYED_SHA)
    assert not has_deployment_evidence(store, {**task, "attempt": 1}, env, DEPLOYED_SHA)
    assert not has_deployment_evidence(store, {**task, "target": {**task["target"], "repo": "org/other"}}, env, DEPLOYED_SHA)
    changed_target = {**task, "result": {**task["result"], "merge_sha": "a" * 40}}
    assert not has_deployment_evidence(store, changed_target, env, DEPLOYED_SHA)


def test_backend_publishes_evidence_for_frontend_without_git_access(tmp_path, monkeypatch):
    work, shared = make_store_repo(tmp_path)
    frontend = tmp_path / "frontend"
    git(tmp_path, "clone", str(shared), str(frontend))
    backend = make_bare_remote(tmp_path, "private-api", {"src/orders/Order.java": "class Order {}\n"})
    seed = tmp_path / "private-api-seed"
    base = git(seed, "rev-parse", "HEAD")
    git(seed, "commit", "--allow-empty", "-m", "target task change")
    target = git(seed, "rev-parse", "HEAD")
    git(seed, "commit", "--allow-empty", "-m", "newer dev deployment")
    deployed = git(seed, "rev-parse", "HEAD")
    git(seed, "push", "origin", "dev")

    web = repo_entry("org/web", "frontend", tmp_path / "web")
    write_config(work, repos=[repo_entry("org/api", "backend", backend), web])
    write_config(frontend, repos=[repo_entry("org/api", "backend", tmp_path / "no-repo-access"), web])
    backend_config, frontend_config = Config.load(work), Config.load(frontend)
    actor = Actor("worker", "backend")
    store = TaskStore(work, backend_config, actor=actor)
    task = make_task(ids.task_id(), base_sha=base, checks=[])
    task["status"] = "merged"
    task["result"]["merge_sha"] = target
    store.create(task)
    unmerged = make_task(ids.task_id(), base_sha=base, checks=[])
    unmerged["status"] = "awaiting_merge"
    unmerged["result"].update(head_sha=target, branch="pr", pr_number=42)
    store.create(unmerged)

    worker = Worker(work, backend_config, WorkerOptions(worker_id="backend"), store=store, logger=lambda _: None)
    live_sha = deployed
    probes = []

    def fetch(_self, env):
        probes.append(env.name)
        return live_sha, None

    monkeypatch.setattr(VersionProbe, "fetch", fetch)
    monkeypatch.setattr(Verifier, "run", lambda *_args, **_kwargs: [])
    before = store.get(task["id"])
    assert worker.run_once() is None  # 无 open 任务，也没开 --wait-deployment
    assert probes == ["dev"]
    assert store.get(task["id"]) == before  # 证据单独提交，不推进任务 revision
    assert not has_deployment_evidence(store, unmerged, backend_config.env("dev"), deployed)
    head = git(work, "rev-parse", "HEAD")
    assert refresh_deployment_evidence(store, backend_config, actor=actor, log=lambda _: None) == []
    assert git(work, "rev-parse", "HEAD") == head

    real_contains = CommitAncestry.contains

    def backend_only(self, *args):
        assert self.root == work, "前端拿到匹配证据时不应尝试读后端 Git"
        return real_contains(self, *args)

    monkeypatch.setattr(CommitAncestry, "contains", backend_only)
    deliver = SimpleNamespace(task_id=task["id"], no_push=False)
    result = cmd_deliver(deliver, frontend_config)
    assert (result["result"], result["observed_sha"]) == ("verified", deployed)

    # 未重验的新版本不能复用旧证明；后端自动复查后，已 verified 也可判断当前版本。
    git(seed, "commit", "--allow-empty", "-m", "another dev deployment")
    live_sha = git(seed, "rev-parse", "HEAD")
    git(seed, "push", "origin", "dev")
    monkeypatch.setattr(CommitAncestry, "contains", lambda self, *args: (
        real_contains(self, *args) if self.root == work else (False, "private repo not readable")
    ))
    verified = store.get(task["id"])
    assert cmd_deliver(deliver, frontend_config)["result"] == "environment_drift"
    assert refresh_deployment_evidence(store, backend_config, actor=actor, log=lambda _: None) == [task["id"]]
    monkeypatch.setattr(CommitAncestry, "contains", backend_only)
    result = cmd_deliver(deliver, frontend_config)
    assert (result["result"], result["observed_sha"]) == ("already_verified", live_sha)
    assert store.get(task["id"]) == verified  # 历史验收和 SHA 未被改写，更没有 accept

    live_sha = base  # 回滚到目标之前，后端不能为它发布正面证明。
    assert refresh_deployment_evidence(store, backend_config, actor=actor, log=lambda _: None) == []
    assert not has_deployment_evidence(store, verified, backend_config.env("dev"), base)


def test_record_result_unblocks_a_manually_committed_direct_delivery(tmp_path):
    """目录模式人工提交后，record-result 把 head_sha 写回去，deliver 才能对部署。

    回归：目录模式默认不提交，人提交完却没有受支持的入口回填 sha，任务卡在
    delivered，「恢复推进」只会回一句「任务缺少 merge_sha/head_sha」。
    """
    work, _bare = make_store_repo(tmp_path)
    backend = make_bare_remote(tmp_path, "api2", {"src/orders/Order.java": "class Order {}\n"})
    write_config(
        work,
        repos=[repo_entry("org/api", "backend", backend), repo_entry("org/web", "frontend", backend)],
    )
    config = Config.load(work)
    store = TaskStore(work, config, actor=Actor("worker", "w1"))
    task = make_task(ids.task_id(), base_sha=git(backend, "rev-parse", "dev"), checks=[])
    store.create(task)

    # 目录模式的典型产物：改动在用户工作副本里，任务单没有任何 sha
    head = "a" * 40
    store.update(
        task["id"],
        expected_revision=task["revision"],
        mutate=lambda t: (
            t.__setitem__("status", "delivered"),
            t["result"].update({"worktree": str(tmp_path), "notes": "直接目录模式"}),
        ),
        event_type="task.status_changed",
        summary="直接目录模式交付",
    )
    before = store.get(task["id"])
    assert before["status"] == "delivered"
    assert not before["result"]["head_sha"]

    code = cli_main(
        [
            "--root",
            str(work),
            "record-result",
            task["id"],
            "--head-sha",
            head,
            "--branch",
            "develop",
        ]
    )
    assert code == 0

    after = store.get(task["id"])
    assert after["result"]["head_sha"] == head
    assert after["result"]["branch"] == "develop"
    # 只回填交付事实，不替人推进状态
    assert after["status"] == "delivered"

    events = [json.loads(p.read_text(encoding="utf-8")) for p in (work / "events" / task["id"]).glob("*.json")]
    assert any(e["type"] == "audit.correction_recorded" for e in events)


def test_deliver_reuses_the_peer_conclusion_instead_of_writing_again(tmp_path, monkeypatch):
    """两端同时验收同一任务时,后写的一方必须复用对端结论,不能再落一份等价快照。

    回归 2026-11-30 事故:两端各写了一份 r12 验收快照(只差 event_id 与时间),
    rebase 必然冲突,sync 永久失败,交接仓上所有 CLI/面板读任务全被卡死。
    """
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    env_url = f"http://127.0.0.1:{httpd.server_address[1]}"

    try:
        work, _bare = make_store_repo(tmp_path)
        backend = make_bare_remote(tmp_path, "api-race", {"src/orders/Order.java": "class Order {}\n"})
        write_config(
            work,
            repos=[repo_entry("org/api", "backend", backend), repo_entry("org/web", "frontend", backend)],
            environments=[
                {
                    "name": "dev",
                    "url": env_url,
                    "version_path": "/version",
                    "shared": False,
                    "concurrency_group": "deploy-dev",
                }
            ],
        )
        config = Config.load(work)
        store = TaskStore(work, config, actor=Actor("worker", "w1"))
        checks = [
            {
                "id": "orders",
                "type": "http",
                "method": "GET",
                "url": "{base_url}/api/orders?page=1",
                "expect_status": 200,
            }
        ]
        task = make_task(ids.task_id(), base_sha=git(backend, "rev-parse", "dev"), checks=checks)
        store.create(task)

        worker = Worker(
            work,
            config,
            WorkerOptions(worker_id="w1", lease_seconds=900, auto_merge=True, heartbeat_interval_seconds=9999),
            store=store,
            codex=FakeCodex({"src/orders/Status.java": "enum Status { OPEN }\n"}),
            host=FakeHost(merged=True, remotes={"org/api": backend}),
            logger=lambda _m: None,
        )
        worker.run_once()
        assert store.get(task["id"])["status"] == "merged"

        monkeypatch.setattr(
            CommitAncestry,
            "contains",
            lambda _self, target, observed: (target == MERGE_SHA and observed == DEPLOYED_SHA, None),
        )

        real_run = Verifier.run

        def run_with_peer(self, task, *, base_url=None, observed_sha=None):
            """跑完真实验收后,模拟对端在同一个 revision 窗口里写下了同一个结论。"""
            results = real_run(self, task, base_url=base_url, observed_sha=observed_sha)
            peer = TaskStore(work, config, actor=Actor("worker", "peer"))
            peer.update(
                task["id"],
                expected_revision=peer.get(task["id"])["revision"],
                mutate=lambda t: t.__setitem__("status", "verified"),
                event_type="verification.completed",
                summary="对端同时验收通过",
            )
            return results

        monkeypatch.setattr(Verifier, "run", run_with_peer)

        code = cli_main(["--root", str(work), "deliver", task["id"]])
        assert code == 0

        final = store.get(task["id"])
        assert final["status"] == "verified"
        events = [json.loads(p.read_text(encoding="utf-8")) for p in (work / "events" / task["id"]).glob("*.json")]
        verification = [e for e in events if e["type"] == "verification.completed"]
        assert len(verification) == 1, "deliver 不该再写第二份等价验收结论"
        assert verification[0]["summary"] == "对端同时验收通过"
    finally:
        httpd.shutdown()


def test_deliver_reuses_peer_deferred_conclusion(tmp_path, monkeypatch):
    work, config, store, task = _make_deployed_task(tmp_path, [])
    monkeypatch.setattr(VersionProbe, "fetch", lambda _self, _env: (DEPLOYED_SHA, None))

    def run_with_peer_defer(_self, current_task, **_kwargs):
        peer = TaskStore(work, config, actor=Actor("worker", "peer"))
        current = peer.get(current_task["id"])
        peer.update(
            current_task["id"],
            expected_revision=current["revision"],
            mutate=lambda t: (
                t.__setitem__("status", "deployed"),
                t.__setitem__(
                    "failure",
                    {
                        "stage": "verification",
                        "message": "peer network timeout",
                        "check_id": None,
                        "severity": "blocking",
                        "category": "environment",
                        "expected": DEPLOYED_SHA,
                        "actual": None,
                        "remediation": "retry",
                        "observed_sha": DEPLOYED_SHA,
                        "retryable": True,
                        "at": "2026-11-05T00:00:00Z",
                    },
                ),
            ),
            event_type="verification.deferred",
            summary="对端已延期验收",
        )
        return []

    monkeypatch.setattr(Verifier, "run", run_with_peer_defer)
    assert cli_main(["--root", str(work), "deliver", task["id"]]) == 0
    final = store.get(task["id"])
    assert final["status"] == "deployed"
    events = [json.loads(p.read_text(encoding="utf-8")) for p in (work / "events" / task["id"]).glob("*.json")]
    deferred = [event for event in events if event["type"] == "verification.deferred"]
    assert len(deferred) == 1


def test_force_deliver_without_target_uses_current_env_sha(tmp_path, monkeypatch):
    """「直接进入验收」对没有任何交付物的任务：以环境当前版本为目标，直接跑检查。

    回归：以前没有 merge_sha/head_sha 的任务会被 studio 层拦下，报「没有可验收的
    交付物」。force 路径现在把环境此刻在跑的 SHA 记为 target/observed，让任务合法
    进入 deployed → verifying → verified，检查结论仍由真实检查决定。
    """
    work, _bare = make_store_repo(tmp_path)
    backend = make_bare_remote(tmp_path, "api-force", {"src/orders/Order.java": "class Order {}\n"})
    write_config(
        work,
        repos=[repo_entry("org/api", "backend", backend), repo_entry("org/web", "frontend", backend)],
        environments=[
            {
                "name": "dev",
                "url": "https://force.example.invalid",
                "version_path": "/version",
                "shared": False,
                "concurrency_group": "deploy-dev",
            }
        ],
    )
    config = Config.load(work)
    store = TaskStore(work, config, actor=Actor("worker", "w1"))
    check = {
        "id": "now",
        "type": "http",
        "method": "GET",
        "url": "{base_url}/now",
        "expect_status": 200,
    }
    task = make_task(ids.task_id(), base_sha=git(backend, "rev-parse", "dev"), checks=[check])
    # 没有任何交付物：没有 PR、没有分支、没有 head_sha/merge_sha
    store.create(task)

    # 环境当前在跑的就是这个 SHA；force 路径把它当作对齐目标
    monkeypatch.setattr(VersionProbe, "fetch", lambda _self, _env: (DEPLOYED_SHA, None))
    monkeypatch.setattr(
        Verifier,
        "run",
        lambda _self, _task, **_kwargs: [
            CheckResult(id="now", status="passed", output="ok", started_at="2026-11-05T00:00:00Z", duration_ms=1, severity="blocking", failure=None)
        ],
    )

    code = cli_main(["--root", str(work), "deliver", task["id"], "--force"])
    assert code == 0
    final = store.get(task["id"])
    assert final["status"] == "verified"
    assert final["deployment"]["target_sha"] == DEPLOYED_SHA
    assert final["deployment"]["observed_sha"] == DEPLOYED_SHA
    assert final["result"]["checks"][0]["status"] == "passed"
    assert schema.errors_for("task", final) == []

    events = [json.loads(p.read_text(encoding="utf-8")) for p in (work / "events" / task["id"]).glob("*.json")]
    assert any(e["type"] == "deployment.completed" and "强制验收" in e.get("summary", "") for e in events)
    assert any(e["type"] == "verification.completed" for e in events)


@pytest.mark.parametrize("cancel_when", ["before", "during_probe"])
def test_force_deliver_cannot_resurrect_cancelled_task(tmp_path, monkeypatch, cancel_when):
    _work, config, store, existing = _make_deployed_task(tmp_path, [], with_proof=False)
    task = make_task(ids.task_id(), base_sha=existing["target"]["base_sha"], checks=[])
    store.create(task)
    if cancel_when == "before":
        store.transition(task["id"], "cancelled", expected_revision=task["revision"], summary="cancel")

    def probe(_probe, _env):
        assert cancel_when == "during_probe", "cancelled tasks must not even probe the environment"
        store.transition(task["id"], "cancelled", expected_revision=task["revision"], summary="cancel")
        return DEPLOYED_SHA, None

    monkeypatch.setattr(VersionProbe, "fetch", probe)
    args = SimpleNamespace(task_id=task["id"], force=True, no_push=False)
    error = TransitionError if cancel_when == "before" else ConflictError
    with pytest.raises(error):
        cmd_deliver(args, config)
    final = store.get(task["id"])
    assert final["status"] == "cancelled"
    assert final["revision"] == task["revision"] + 1
    assert final["deployment"]["target_sha"] is None


def test_force_deliver_without_target_but_probe_fails_reports_error(tmp_path, monkeypatch):
    """强制验收读不到环境版本时如实报错，不伪造一个 SHA 写进任务单。"""
    work, _bare = make_store_repo(tmp_path)
    backend = make_bare_remote(tmp_path, "api-force2", {"src/orders/Order.java": "class Order {}\n"})
    write_config(
        work,
        repos=[repo_entry("org/api", "backend", backend), repo_entry("org/web", "frontend", backend)],
        environments=[
            {
                "name": "dev",
                "url": "https://force.example.invalid",
                "version_path": "/version",
                "shared": False,
                "concurrency_group": "deploy-dev",
            }
        ],
    )
    config = Config.load(work)
    store = TaskStore(work, config, actor=Actor("worker", "w1"))
    task = make_task(ids.task_id(), base_sha=git(backend, "rev-parse", "dev"), checks=[])
    store.create(task)

    monkeypatch.setattr(VersionProbe, "fetch", lambda _self, _env: (None, "版本接口不可达"))
    code = cli_main(["--root", str(work), "deliver", task["id"], "--force"])
    assert code == 1  # handoff_error
    final = store.get(task["id"])
    assert final["status"] == "open"
    assert final["deployment"]["status"] == "pending"
    assert not final["deployment"]["target_sha"]


def test_record_result_rejects_a_malformed_sha(tmp_path):
    """写坏 sha 会让部署永远对不上，宁可在入口就拒绝。"""
    work, _bare = make_store_repo(tmp_path)
    backend = make_bare_remote(tmp_path, "api3", {"src/orders/Order.java": "class Order {}\n"})
    write_config(
        work,
        repos=[repo_entry("org/api", "backend", backend), repo_entry("org/web", "frontend", backend)],
    )
    config = Config.load(work)
    store = TaskStore(work, config, actor=Actor("worker", "w1"))
    task = make_task(ids.task_id(), base_sha=git(backend, "rev-parse", "dev"), checks=[])
    store.create(task)

    # cli_main 把错误转成返回码（schema_error = 3），不往上抛
    for bad in ("abc", "z" * 40):
        code = cli_main(["--root", str(work), "record-result", task["id"], "--head-sha", bad])
        assert code == 3, f"{bad!r} 应当以 schema_error 拒绝，实际返回 {code}"
    # 拒绝之后任务单不能被写脏
    assert not store.get(task["id"])["result"]["head_sha"]


def test_force_deliver_on_failed_deployed_task_reverifies_cleanly(tmp_path, monkeypatch):
    """回归：对 failed(verification) 且已部署对齐的任务强制验收。

    以前面板不归一状态、cmd_deliver 写结论时 failed→failed 撞「状态没有变化」，
    面板只显示 invalid_transition 天书。修复后先经 request_reverify 归一到 deployed，
    再正常跑验收并写 verified。
    """
    work, _bare = make_store_repo(tmp_path)
    backend = make_bare_remote(tmp_path, "api-failed-force", {"src/orders/Order.java": "class Order {}\n"})
    write_config(
        work,
        repos=[repo_entry("org/api", "backend", backend), repo_entry("org/web", "frontend", backend)],
        environments=[
            {
                "name": "dev",
                "url": "https://failed-force.example.invalid",
                "version_path": "/version",
                "shared": False,
                "concurrency_group": "deploy-dev-force",
            }
        ],
    )
    config = Config.load(work)
    store = TaskStore(work, config, actor=Actor("worker", "w1"))
    check = {
        "id": "now",
        "type": "http",
        "method": "GET",
        "url": "{base_url}/now",
        "expect_status": 200,
    }
    task = make_task(ids.task_id(), base_sha=git(backend, "rev-parse", "dev"), checks=[check])
    store.create(task)

    # 构造「验收失败且交付已部署对齐」的任务单：failed(verification) + deployment 对齐。
    # 走 store.fail + store._write 正常提交，避免留下未提交改动被 sync 拒绝。
    store.fail(
        task["id"], stage="verification", message="旧检查失败",
        actor=Actor("worker", "w1"),
    )

    def mark_deployed(t: dict) -> None:
        t["deployment"]["status"] = "deployed"
        t["deployment"]["target_sha"] = DEPLOYED_SHA
        t["deployment"]["observed_sha"] = DEPLOYED_SHA
        t["deployment"]["updated_at"] = "2026-11-05T00:00:00Z"

    store._write(
        task["id"], mark_deployed, event_type="deployment.completed",
        summary="构造：已部署对齐", actor=Actor("worker", "w1"),
    )

    monkeypatch.setattr(VersionProbe, "fetch", lambda _self, _env: (DEPLOYED_SHA, None))
    monkeypatch.setattr(
        Verifier,
        "run",
        lambda _self, _task, **_kwargs: [
            CheckResult(id="now", status="passed", output="ok", started_at="2026-11-05T00:00:00Z",
                        duration_ms=1, severity="blocking", failure=None)
        ],
    )

    code = cli_main(["--root", str(work), "deliver", task["id"], "--force"])
    assert code == 0, f"强制验收 failed 已部署任务失败，返回码 {code}"
    final = store.get(task["id"])
    assert final["status"] == "verified"
    assert final["failure"] is None

    events = [json.loads(p.read_text(encoding="utf-8")) for p in (work / "events" / task["id"]).glob("*.json")]
    assert any(e["type"] == "verification.retry_requested" for e in events)  # 先归一到 deployed
    assert any(e["type"] == "verification.completed" for e in events)  # 再正常验收

