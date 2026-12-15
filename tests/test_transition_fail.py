"""人工发现交付不可用时的出口：transition --to failed 写结构化 failure，
以及 deployed（尚未通过验收）任务允许 amend 验收契约。

背景：这两个入口缺失时，`require_business_evidence` 任务会形成死锁——
业务实测证明交付有缺陷，但既不能标 failed（schema 要求 failure 非空，
而只有 deliver 的检查失败才会写它），也不能 amend（要求 failed+verification）。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest
from helpers import git, make_bare_remote, make_store_repo, make_task, repo_entry, write_config

from handoff import ids
from handoff.cli import cmd_amend, cmd_transition
from handoff.config import Config
from handoff.errors import SchemaError
from handoff.store import Actor, TaskStore

DEPLOYED_SHA = "c" * 40
MERGE_SHA = "b" * 40


def _deployed_task(tmp_path, *, status="deployed"):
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
    task = make_task(ids.task_id(), base_sha=git(backend, "rev-parse", "dev"))
    task["status"] = status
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
    return work, config, store, task


def _transition_args(task_id, *, to="failed", reason="业务实测失败：接口恒定 500", stage="verification"):
    return argparse.Namespace(
        task_id=task_id,
        to=to,
        expected_revision=1,
        reason=reason,
        failure_stage=stage,
        actor="cli",
        no_push=True,
    )


def _amend_args(task_id, from_file, *, reason="修正验收标准"):
    return argparse.Namespace(
        task_id=task_id,
        from_file=str(from_file),
        contract=None,
        reason=reason,
        expected_revision=None,
        actor="cli",
        no_push=True,
    )


def test_transition_to_failed_records_structured_failure(tmp_path):
    work, config, store, task = _deployed_task(tmp_path)

    brief = cmd_transition(_transition_args(task["id"]), config)

    assert brief["status"] == "failed"
    final = store.get(task["id"])
    assert final["status"] == "failed"
    assert final["failure"]["stage"] == "verification"
    assert "500" in final["failure"]["message"]
    # 观测版本来自 deployment.observed_sha，方便事后对账
    assert final["failure"]["observed_sha"] == DEPLOYED_SHA


def test_transition_to_failed_requires_reason(tmp_path):
    _work, config, store, task = _deployed_task(tmp_path)

    with pytest.raises(SchemaError):
        cmd_transition(_transition_args(task["id"], reason="   "), config)

    assert store.get(task["id"])["status"] == "deployed"


def test_failed_transition_unblocks_amend(tmp_path):
    """先标失败、再改验收契约，是原死锁缺少的那条通路。"""
    work, config, store, task = _deployed_task(tmp_path)
    cmd_transition(_transition_args(task["id"]), config)

    amendment = tmp_path / "amendment.json"
    amendment.write_text(
        json.dumps(
            {
                "acceptance": {
                    "environment": "dev",
                    "checks": [
                        {
                            "id": "resubmit-reachable",
                            "type": "http",
                            "severity": "blocking",
                            "method": "POST",
                            "url": "{base_url}/saas/payment/transfer/submit",
                            "body": "{}",
                            "expect_status": 401,
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    cmd_amend(_amend_args(task["id"], amendment), config)

    final = store.get(task["id"])
    assert final["acceptance"]["checks"][0]["id"] == "resubmit-reachable"


def test_amend_allowed_on_deployed_without_failure(tmp_path):
    """还没有通过验收的 deployed 任务可以直接修契约，不必先伪造一次失败。"""
    _work, config, store, task = _deployed_task(tmp_path)

    amendment = tmp_path / "amendment.json"
    amendment.write_text(
        json.dumps(
            {
                "acceptance": {
                    "environment": "dev",
                    "checks": [
                        {
                            "id": "resubmit-reachable",
                            "type": "http",
                            "severity": "blocking",
                            "method": "POST",
                            "url": "{base_url}/saas/payment/transfer/submit",
                            "body": "{}",
                            "expect_status": 401,
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    cmd_amend(_amend_args(task["id"], amendment), config)

    final = store.get(task["id"])
    assert final["status"] == "deployed"
    assert final["failure"] is None
    assert final["acceptance"]["checks"][0]["id"] == "resubmit-reachable"


def test_amend_still_rejects_non_verification_failure(tmp_path):
    _work, config, store, task = _deployed_task(tmp_path)
    store.fail(task["id"], stage="codex", message="模型超时", expected_revision=1)

    amendment = tmp_path / "amendment.json"
    amendment.write_text(json.dumps({"acceptance": {"environment": "dev", "checks": []}}), encoding="utf-8")

    with pytest.raises(SchemaError):
        cmd_amend(_amend_args(task["id"], amendment), config)