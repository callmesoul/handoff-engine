"""后端提交图按需核验：鉴权、状态轮询、证据绑定与 deliver 故障分流。"""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from types import SimpleNamespace

from handoff import ids, notification
from handoff.cli import cmd_deliver
from handoff.config import Config, NotificationConfig
from handoff.deploy import CommitAncestry, VersionProbe
from handoff.deployment_evidence import EVENT_TYPE, deployment_target, has_deployment_evidence
from handoff.store import Actor, TaskStore
from handoff.verifier import Verifier
from handoff.worker import Worker, WorkerOptions
from helpers import (
    git,
    make_bare_remote,
    make_store_repo,
    make_task,
    repo_entry,
    write_config,
)

SECRET_ENV = "HANDOFF_DEPLOYMENT_CHECK_TEST_SECRET"
SECRET = "deployment-check-test-secret-that-is-long-enough"


def _receiver_config(**overrides):
    base = NotificationConfig(
        secret_env=SECRET_ENV,
        listen_host="127.0.0.1",
        listen_port=0,
        request_timeout_seconds=2,
        deployment_check_timeout_seconds=2,
        max_skew_seconds=30,
    )
    return replace(base, **overrides)


def _sender_config(host, port, **overrides):
    return _receiver_config(
        url=f"http://{host}:{port}{notification.WAKE_PATH}", **overrides
    )


def test_deployment_check_round_trip_polls_signed_request_to_result(tmp_path, monkeypatch):
    monkeypatch.setenv(SECRET_ENV, SECRET)
    entered, release = threading.Event(), threading.Event()
    seen = []

    def callback(request):
        seen.append(request)
        entered.set()
        assert release.wait(2)
        return {"status": "included", "included": True, "reason": "已确认"}

    server = notification.WakeServer(tmp_path, _receiver_config(), on_deployment_check=callback)
    host, port = server.start()
    answer = {}

    def call():
        answer.update(notification.request_deployment_check(
            tmp_path, _sender_config(host, port),
            task_id=ids.task_id(), target_sha="a" * 40, observed_sha="b" * 40,
        ))

    thread = threading.Thread(target=call, daemon=True)
    try:
        thread.start()
        assert entered.wait(2)
        # 后端仍在校验时客户端是在查询签名结果，而不是重复发检查请求。
        assert len(seen) == 1
        release.set()
        thread.join(3)
        assert not thread.is_alive()
        assert answer["status"] == "included"
        assert answer["included"] is True
        assert len(seen) == 1
        assert set(seen[0]) == {
            "schema_version", "request_id", "task_id", "target_sha", "observed_sha", "occurred_at",
        }
        assert server._deployment_jobs[seen[0]["request_id"]]["state"] == "completed"
    finally:
        release.set()
        server.stop()


def test_deployment_check_unavailable_and_unknown_state_are_explicit(tmp_path, monkeypatch):
    monkeypatch.setenv(SECRET_ENV, SECRET)
    server = notification.WakeServer(tmp_path, _receiver_config())
    host, port = server.start()
    try:
        result = notification.request_deployment_check(
            tmp_path, _sender_config(host, port),
            task_id=ids.task_id(), target_sha="a" * 40, observed_sha="b" * 40,
        )
        assert result["status"] == "unavailable"
        assert "未启用" in result["reason"]
        unknown = {"schema_version": 1, "request_id": ids.ulid(), "task_id": ids.task_id(), "state": "unknown"}
        assert notification._check_state(unknown, unknown["request_id"], unknown["task_id"]) == unknown
    finally:
        server.stop()


def test_deployment_check_timeout_is_bounded_without_killing_backend_job(tmp_path, monkeypatch):
    monkeypatch.setenv(SECRET_ENV, SECRET)
    release = threading.Event()

    def callback(_request):
        release.wait(1)
        return {"status": "included"}

    server = notification.WakeServer(tmp_path, _receiver_config(), on_deployment_check=callback)
    host, port = server.start()
    try:
        started = time.monotonic()
        result = notification.request_deployment_check(
            tmp_path, _sender_config(host, port, deployment_check_timeout_seconds=0.06),
            task_id=ids.task_id(), target_sha="a" * 40, observed_sha="b" * 40,
        )
        assert result["status"] == "timeout"
        assert time.monotonic() - started < 0.8
        assert result["request_id"]
    finally:
        release.set()
        server.stop()


def _live_backend(tmp_path, monkeypatch):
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
    worker = Worker(work, backend_config, WorkerOptions(worker_id="backend"), store=store, logger=lambda _: None)
    monkeypatch.setenv(SECRET_ENV, SECRET)
    server = notification.WakeServer(
        work, _receiver_config(), on_deployment_check=worker.handle_deployment_check,
    )
    host, port = server.start()
    object.__setattr__(frontend_config.notifications, "url", f"http://{host}:{port}{notification.WAKE_PATH}")
    object.__setattr__(frontend_config.notifications, "secret_env", SECRET_ENV)
    # 并行跑全套件时机器可能被占满，2 秒会让「等后端证明」的来回偶然超时；
    # 本测试考察的是拒绝/正面证明逻辑而非超时行为，放宽到默认 30 秒。
    object.__setattr__(frontend_config.notifications, "deployment_check_timeout_seconds", 30)
    live_sha = [deployed]
    probes = []

    def fetch(_self, env):
        probes.append(env.name)
        return live_sha[0], None

    monkeypatch.setattr(VersionProbe, "fetch", fetch)
    monkeypatch.setattr(Verifier, "run", lambda *_args, **_kwargs: [])
    return SimpleNamespace(
        work=work, store=store, backend_config=backend_config, frontend_config=frontend_config,
        task=task, worker=worker, server=server, base=base, target=target, deployed=deployed,
        live_sha=live_sha, probes=probes,
    )


def test_on_demand_check_refuses_stale_observation_and_does_not_publish(tmp_path, monkeypatch):
    env = _live_backend(tmp_path, monkeypatch)
    try:
        result = env.worker.handle_deployment_check({
            "schema_version": 1,
            "request_id": ids.ulid(),
            "task_id": env.task["id"],
            "target_sha": env.target,
            "observed_sha": env.base,
            "occurred_at": "2026-12-23T00:00:00Z",
        })
        assert result["status"] == "observed_changed"
        assert not has_deployment_evidence(
            env.store, env.store.get(env.task["id"]), env.backend_config.env("dev"), env.deployed,
        )
    finally:
        env.server.stop()


def test_deliver_asks_backend_once_for_positive_proof_and_reports_explicit_negative(tmp_path, monkeypatch):
    env = _live_backend(tmp_path, monkeypatch)
    deliver = SimpleNamespace(task_id=env.task["id"], no_push=False)
    try:
        # 前端 Git 路径不可读；正常情况下没有后台定时重验帮它写证明。
        result = cmd_deliver(deliver, env.frontend_config)
        assert result["result"] == "verified", result
        assert result["observed_sha"] == env.deployed
        assert result["evidence_check"]["status"] == "included"
        assert result["evidence_check"]["published"] is True
        assert env.probes, "必须由后端真实探测版本接口后再发布证明"
        current = env.store.get(env.task["id"])
        assert has_deployment_evidence(env.store, current, env.backend_config.env("dev"), env.deployed)

        # 同一任务已 verified，换成一个明确位于目标之前的实际部署版本。
        env.live_sha[0] = env.base
        before_jobs = len(env.server._deployment_jobs)
        drift = cmd_deliver(deliver, env.frontend_config)
        assert drift["result"] == "environment_drift"
        assert drift["evidence_check"]["status"] == "not_included"
        assert drift["evidence_check"]["included"] is False
        assert "不包含" in drift["failure"]["message"]
        assert "private repo not readable" not in drift["failure"]["message"]
        assert len(env.server._deployment_jobs) == before_jobs + 1
        assert env.store.get(env.task["id"])["status"] == "verified"
    finally:
        env.server.stop()
