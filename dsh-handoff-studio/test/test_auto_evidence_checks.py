"""回归：非 payment/review 域的任务也能自动补证据。

真实卡单 ho-20261211-01M9HZ3ZHSJK93QRC88S2ZJGNQ 暴露了两个问题：

1. `_auto_probe` 在没有 paymentId 时直接返回 error，自动补证据永远 idle——
   即使本轮验收已经打出了真实的 dev HTTP 观测（wallet-pay-auth-required）。
2. 观测与证据正文都绑死在 payment/review 的 detail/coverage 形状上，
   任何别的业务域都无法进入事实块。

修复：从 `result.checks` 里已通过的 http 检查输出提取真实观测，作为通用取数通道。
这里钉住三条：

- 有通过的 http 检查 → 即使没有 paymentId 也能推进；
- 没有通过的 http 检查 → 仍然什么都不写（不许拿失败/环境异常当观测）；
- 事实块按来源正确渲染，且证据正文能通过引擎的观测判据。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ENGINE_DIR = Path(__file__).resolve().parents[1] / "engine"
ENGINE_SRC = Path(__file__).resolve().parents[1].parent / "src"
for extra in (str(ENGINE_SRC), str(ENGINE_DIR)):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from handoff import acceptance_report as engine_report  # noqa: E402
from handoff_studio import auto_evidence as ae  # noqa: E402


def _task(**over):
    task = {
        "id": "ho-wallet-1",
        "title": "钱包扣款返回 ORDER_NOT_PENDING_PAYMENT",
        "status": "deployed",
        "attempt": 2,
        "require_business_evidence": True,
        "requirement": "订单 72 详情显示可付款，钱包扣款报 ORDER_NOT_PENDING_PAYMENT。",
        "target": {"repo": "acme/api", "base_ref": "develop"},
        "deployment": {
            "url": "https://api.example.dev",
            "observed_sha": "a" * 40,
            "target_sha": "a" * 40,
        },
        "acceptance": {"report": "必须有实测", "checks": []},
        "result": {"verification_outcome": ae.AWAITING},
    }
    task.update(over)
    return task


def _passed_http_checks():
    return [
        {
            "id": "version",
            "type": "http",
            "status": "passed",
            "method": "GET",
            "url": "{base_url}/version",
            "output": "GET https://api.example.dev/version → HTTP 200\nPASS $.sha = 'a" + "a" * 39 + "'",
            "observed_sha": "a" * 40,
            "severity": "blocking",
        },
        {
            "id": "wallet-pay-auth-required",
            "type": "http",
            "status": "passed",
            "method": "POST",
            "url": "{base_url}/saas/wallet/pay",
            "output": (
                "POST https://api.example.dev/saas/wallet/pay → HTTP 401\n"
                "PASS $.code = 401\nPASS $.errorCode = 'AUTH_UNAUTHORIZED_ACCESS'"
            ),
            "observed_sha": "a" * 40,
            "severity": "blocking",
        },
    ]


# -- 没有 paymentId 时不应再卡死 ------------------------------------------


def test_payment_id_absent_is_normal_for_other_domains():
    task = _task()
    assert ae.payment_id_from(task) is None


def test_decide_uses_http_checks_when_probe_unavailable():
    task = _task()
    task["result"]["checks"] = _passed_http_checks()
    # probe=None 代表「专用探测器不适用」（无 paymentId）
    out = ae.decide(task, None)
    assert out["action"] == "evidence"
    assert "HTTP 检查" in out["reason"]


def test_decide_stays_idle_without_any_observation():
    task = _task()
    task["result"]["checks"] = []
    out = ae.decide(task, None)
    assert out["action"] == "idle"
    assert "没有可复用的 HTTP 检查观测" in out["reason"]


# -- 只认通过的 http 检查 --------------------------------------------------


def test_failed_checks_are_not_observation():
    task = _task()
    checks = _passed_http_checks()
    for check in checks:
        check["status"] = "failed"
        check["failure"] = {"category": "environment"}
    task["result"]["checks"] = checks
    assert ae.observation_from_checks(task) is None


def test_repo_script_output_is_not_dev_observation():
    task = _task()
    task["result"]["checks"] = [
        {
            "id": "go-test",
            "type": "repo_script",
            "status": "passed",
            "output": "ok sPlayer/server/service/order 1.2s",
        }
    ]
    assert ae.observation_from_checks(task) is None


def test_http_check_output_is_extracted_verbatim():
    task = _task()
    task["result"]["checks"] = _passed_http_checks()
    obs = ae.observation_from_checks(task)
    assert obs is not None
    assert obs["source"] == "acceptance_checks"
    assert obs["observed_sha"] == "a" * 40
    assert len(obs["checks"]) == 1
    blob = json.dumps(obs, ensure_ascii=False)
    assert "wallet-pay-auth-required" in blob
    assert "AUTH_UNAUTHORIZED_ACCESS" in blob
    assert "HTTP 401" in blob


# -- 事实块与引擎判据 ------------------------------------------------------


def test_facts_block_from_checks_used_by_compose():
    task = _task()
    task["result"]["checks"] = _passed_http_checks()
    obs = ae.observation_from_checks(task)
    body = ae.compose(task, obs, None)
    assert "本轮 dev 验收 HTTP 检查原样摘录" in body
    assert "wallet-pay-auth-required" in body


@pytest.mark.parametrize("status", [401, 403])
def test_checks_based_body_passes_engine_evidence_gate(status):
    task = _task()
    task["result"]["checks"] = _passed_http_checks()
    for check in task["result"]["checks"]:
        check["output"] = check["output"].replace("HTTP 401", f"HTTP {status}（期望 {status}）")
    obs = ae.observation_from_checks(task)
    body = ae.compose(task, obs, None)
    assert f"HTTP {status}" in body
    assert engine_report.has_environment_evidence(body) is True


def test_compose_prefers_special_probe_when_available():
    task = _task()
    task["result"]["checks"] = _passed_http_checks()
    probe = {
        "auth_failed": False,
        "version": {"http": 200, "sha": "b" * 40},
        "api": {"base": "https://api.example.dev/api"},
        "detail": {
            "http": 200,
            "data": {"paymentId": 86, "status": "pending", "coverage": {"state": "PARTIAL"}},
        },
        "lists": {"pending": {"http": 200, "count": 1, "rows": []},
                  "paid": {"http": 200, "count": 0, "rows": []}},
        "checks": {},
    }
    obs = ae.observation(probe)
    body = ae.compose(task, obs, None)
    assert "探测器只读原样摘录" in body
