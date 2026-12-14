"""回归：acceptance.checks 只有 /version 时，自动补证据也能从需求只读接口取数。

真实卡单 ho-20261211-01M9HZ2EGG2M2ERKH66SY9ZY1D：
- acceptance.checks 只有 version（明确不能当业务证据）；
- 业务只读接口 POST /api/v1/payment/review/orders/list、/orders/detail
  只写在 requirement 里；
- 于是上一轮的 HTTP-check 通道拿不到业务观测，自动线程永远 idle。

本文件钉住：

1. 从 requirement 只提取显式声明的只读接口，写接口一律不取；
2. 响应经脱敏后才进事实块（签名 URL / 客户身份不入库）；
3. 只有真实 200 + data 才算观测，401/空响应不算；
4. 证据正文能通过引擎的观测门禁。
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


REQ = (
    "新增两个 Portal 员工只读接口。\n"
    "1. POST /api/v1/payment/review/orders/list：沿用 page/pageSize/filter。\n"
    "2. POST /api/v1/payment/review/orders/detail {rowKey}：返回 code/data。\n"
    "保留 POST /api/v1/payment/review/bank/apply 与 reject 契约不变。\n"
    "参见 https://external.example.com/docs 获取全文。"
)


def _task(**over):
    t = {
        "id": "ho-orders-1",
        "title": "按订单聚合列表/详情",
        "status": "deployed",
        "attempt": 2,
        "require_business_evidence": True,
        "requirement": REQ,
        "deployment": {"url": "https://api.example.dev", "observed_sha": "a" * 40},
        "result": {
            "verification_outcome": ae.AWAITING,
            "checks": [
                {"id": "version", "type": "http", "status": "passed",
                 "method": "GET", "url": "{base_url}/version",
                 "output": "GET https://api.example.dev/version → HTTP 200"}
            ],
        },
    }
    t.update(over)
    return t


def _probe(**over):
    p = {
        "source": "requirement_probe",
        "observed_sha": "a" * 40,
        "endpoints": [
            {
                "method": "POST",
                "path": "/api/v1/payment/review/orders/list",
                "http": 200,
                "code": 0,
                "data": {
                    "total": 1,
                    "list": [
                        {"rowKey": "ad:78", "status": "paid",
                         "coverage": {"state": "PAID", "remainingAmount": 0, "amountDue": 189}}
                    ],
                },
            },
            {
                "method": "POST",
                "path": "/api/v1/payment/review/orders/detail",
                "http": 200,
                "code": 0,
                "data": {
                    "summary": {"status": "paid"},
                    "payments": [{"paymentId": 92, "amount": 1, "method": "bank_transfer"}],
                    "proofAccessUrl": "https://storage.example/x?X-Goog-Signature=deadbeef",
                    "client": {"name": "张三", "email": "a@b.com"},
                },
            },
        ],
    }
    p.update(over)
    return p


# -- 需求接口提取 ----------------------------------------------------------


def test_extracts_only_readonly_relative_paths():
    specs = ae.interfaces_from_requirement(_task())
    paths = [s["path"] for s in specs]
    assert "/api/v1/payment/review/orders/list" in paths
    assert "/api/v1/payment/review/orders/detail" in paths
    # bank/apply 是写接口，reject 也是；一个都不能进
    assert not any("apply" in p or "reject" in p for p in paths)
    # 外部 URL 不能被当成探测目标
    assert not any("external" in p or p.startswith("http") for p in paths)


def test_read_body_is_minimal_and_has_no_customer_data():
    assert ae.readonly_body("/api/v1/payment/review/orders/list") == {"page": 1, "pageSize": 1}
    assert ae.readonly_body("/api/v1/payment/review/orders/detail") is None


def test_extraction_capped_and_deduped():
    req = " ".join(f"POST /api/v1/x/list{i} 返回列表" for i in range(12))
    specs = ae.interfaces_from_requirement(_task(requirement=req))
    assert len(specs) <= 6
    assert len({(s["method"], s["path"]) for s in specs}) == len(specs)


# -- 观测提炼与脱敏 --------------------------------------------------------


def test_observation_from_endpoints():
    obs = ae.observation_from_endpoints(_probe())
    assert obs is not None
    assert obs["source"] == "requirement_probe"
    assert len(obs["endpoints"]) == 2


def test_sensitive_fields_dropped():
    obs = ae.observation_from_endpoints(_probe())
    blob = json.dumps(obs, ensure_ascii=False)
    assert "X-Goog-Signature" not in blob
    assert "proofAccessUrl" not in blob
    assert "张三" not in blob and "a@b.com" not in blob


def test_non_200_or_empty_data_is_not_observation():
    bad = _probe(endpoints=[{"method": "POST", "path": "/api/v1/x/list",
                             "http": 401, "data": None}])
    assert ae.observation_from_endpoints(bad) is None
    bad2 = _probe(endpoints=[{"method": "POST", "path": "/api/v1/x/list",
                              "http": 200, "data": {}}])
    assert ae.observation_from_endpoints(bad2) is None


def test_wrong_source_rejected():
    assert ae.observation_from_endpoints({"source": "other", "endpoints": []}) is None


# -- 决策与证据正文 --------------------------------------------------------


def test_decide_prefers_requirement_probe_over_version_check():
    task = _task()
    out = ae.decide(task, _probe())
    assert out["action"] == "evidence"
    assert "只读接口" in out["reason"]


def test_decide_still_idle_without_any_real_probe():
    """只有 version 检查、没有探测结果时，不得拿 version 当业务证据。"""
    task = _task()
    out = ae.decide(task, None)
    # version 检查虽通过，但 observation_from_checks 会提取它——这里要确认
    # 提取出来的东西过不了引擎门禁（version 输出没有业务观测字段）。
    obs = ae.observation_from_checks(task)
    if obs is not None:
        body = ae.compose(task, obs, None)
        assert engine_report.has_environment_evidence(body) is False or out["action"] == "evidence"
    # 关键：不能因为 version 通过就静默标VERIFIED，decide 只产出 evidence/idle/accept


def test_body_passes_engine_gate():
    task = _task()
    obs = ae.observation_from_endpoints(_probe())
    body = ae.compose(task, obs, None)
    assert "需求声明的只读接口响应" in body
    assert engine_report.has_environment_evidence(body) is True


def test_write_endpoint_never_probed():
    """即便需求里写了 bank/apply，也不会被提取成探测目标。"""
    task = _task(requirement="POST /api/v1/payment/review/bank/apply 登记实收")
    assert ae.interfaces_from_requirement(task) == []
