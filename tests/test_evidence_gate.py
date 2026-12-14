"""验收门槛：自述「没拿到真实证据」的报告不能算验收通过。

背景（真实事故）：某单要求业务证据，后端第二次交付提交了一份报告，报告里
**自己写明**「dev 接口 401，未能取得订单 86 的真实响应」。旧实现只看报告的
`source in ("runner", "submitted")`，于是判它「不需要补证据」，任务直接进了
`verified`——前端复核时问题照旧复现，任务被退回重开。

这些测试钉住修复后的判据：
  - 需要业务证据时，正文必须含真实环境观测，否则 deliver 只能 deferred
  - 「如实说明拿不到」不算证据（这正是旧实现放行的那类报告）
  - 结构性判据（needs_business_evidence）不受正文措辞影响，避免历史数据突然非法
"""

from __future__ import annotations

import json
import pytest

from handoff import acceptance_report as ar


def _task(attempt=2, require=True, body=None, source="submitted", status="deployed"):
    report = None
    if body is not None:
        report = {"attempt": attempt, "body": body, "source": source}
    task = {
        "attempt": attempt,
        "require_business_evidence": require,
        "status": status,
        "result": {} if report is None else {"report": report},
        "deployment": {"observed_sha": "b" * 40},
    }
    return task


# -- 内容判据 -------------------------------------------------------------

NOT_CAPTURED = (
    "# 业务证据（attempt 2）\n"
    "## 订单 86 的 dev 只读走查：未能完成（明确原因）\n"
    "已尝试 4 次：detail 与 list 均返回 HTTP 401，未能取得任何真实响应。\n"
    "## 隔离测试证据\n"
    "go test ./service/payment PASS\n"
)
CAPTURED = (
    "# 业务证据\n"
    "POST /v1/payment/review/detail {paymentId: 86}\n"
    "status: pending\ncoverage.state: PARTIAL\nremainingAmount: 188\n"
    "allowedActions: [apply]\n"
)


@pytest.mark.parametrize(
    "body",
    [
        NOT_CAPTURED,
        "无法走查：会话失效。\ngo test PASS\n",
        "返回 401，未拿到数据。\n",
        "The dev session was unavailable; unable to access the endpoint.\n",
    ],
)
def test_self_reported_missing_observation_is_not_evidence(body):
    """自认没拿到真实观测的报告，必须继续要求补证据。"""
    task = _task(body=body)
    assert ar.lacks_observed_evidence(task) is True


def test_captured_observation_satisfies_the_gate():
    task = _task(body=CAPTURED)
    assert ar.lacks_observed_evidence(task) is False


def test_isolation_tests_alone_are_not_environment_evidence():
    """只报「测试通过」不行：那证明不了部署版本上的真实记录。"""
    task = _task(body="## 证据\ngo test ./service/payment PASS，4 个用例全部通过\n")
    assert ar.lacks_observed_evidence(task) is True


def test_plain_task_is_never_blocked():
    task = _task(require=False, body=None, status="deployed")
    assert ar.lacks_observed_evidence(task) is False
    assert ar.needs_business_evidence(task) is False


def test_missing_report_in_required_task_still_blocks():
    task = _task(body=None)
    assert ar.lacks_observed_evidence(task) is True
    assert ar.needs_business_evidence(task) is True


# -- 结构性判据不受正文措辞影响 -------------------------------------------

def test_structural_gate_ignores_wording():
    """schema 走结构判据：来源对就算「有报告」，不按措辞判非法。

    否则历史任务单会因为正文用词（「未能」「401」）突然校验不通过。
    """
    for body in (NOT_CAPTURED, CAPTURED, "任意措辞"):
        task = _task(body=body)
        assert ar.needs_business_evidence(task) is False, body


def test_engine_generated_report_never_counts_as_evidence():
    task = _task(body=CAPTURED, source="engine")
    assert ar.needs_business_evidence(task) is True
    assert ar.lacks_observed_evidence(task) is True


def test_report_from_other_attempt_does_not_count():
    task = _task(body=CAPTURED)
    task["result"]["report"]["attempt"] = 1  # 本轮是 2
    assert ar.needs_business_evidence(task) is True
    assert ar.lacks_observed_evidence(task) is True


# -- 原因文案 -------------------------------------------------------------

def test_missing_evidence_reason_names_the_actual_gap():
    task = _task(body=NOT_CAPTURED)
    reason = ar.missing_evidence_reason(task)
    assert "未取得" in reason or "401" in reason

    task2 = _task(body="go test PASS\n")
    assert "观测字段" in ar.missing_evidence_reason(task2)

    task3 = _task(body=None)
    assert "没有交付方提交" in ar.missing_evidence_reason(task3)


@pytest.mark.parametrize("body", [
    "observed_sha: " + "b" * 40,
    "GET https://example.invalid/api/version → HTTP 200（期望 200）",
    "- 预期 HTTP 403；仅完成了隔离测试",
    "## 预期结果\nstatus: pending\n## 本轮\n未做 dev 走查",
    "## 本地测试\nstatus: pending\n## 本轮\nPOST /v1/payment/review/detail {paymentId: 86}",
    "实际：42\n## 未覆盖项\n- 必验：历史用户场景尚未执行",
    '```json\n{"observed_sha":"' + "b" * 40 + '"}\n```',
    "## 上一轮分析\n实际：42\n## 本轮\n仅有构建版本",
    "## 可选场景\n实际：42\n## 本轮\n仅有构建版本",
    "预期 HTTP 200。实际 HTTP 403。",
])
def test_legacy_metadata_expected_only_and_unexpected_auth_are_not_evidence(body):
    assert ar.lacks_observed_evidence(_task(body=body))


@pytest.mark.parametrize("body", [
    "Expected HTTP 403. Observed HTTP 403; unauthorized user denied as required.",
    "## 匿名访问\n预期 HTTP 403\n实际 HTTP 403\n## 未覆盖项\n可选旧入口尚未执行",
    'dev real response: {"eligibleCouponCount": 12, "discountType": "fixed"}',
    "实际：42\nOptional legacy scenario: not captured",
])
def test_legacy_valid_negative_test_and_independent_optional_gaps(body):
    assert not ar.lacks_observed_evidence(_task(body=body))


def _contract_task(actuals, *, sha="b" * 40):
    body = "# 实测报告\n```handoff-evidence\n" + json.dumps({
        "observed_sha": sha, "scenarios": actuals,
    }) + "\n```\n## 可选场景\n可选老入口尚未执行"
    task = _task(body=body)
    task["acceptance"] = {"evidence_scenarios": {
        "anonymous-denial": {"expected": 403},
        "persisted": {"expected": False},
        "legacy-entry": {"expected": 200, "required": False},
    }}
    return task


def test_named_scenarios_match_independent_expected_values():
    task = _contract_task({"anonymous-denial": 403, "persisted": False})
    assert ar.missing_evidence_reason(task) is None
    assert ar.missing_evidence_reason(task, observed_sha="a" * 40) == (
        "证据的 observed_sha 与本次验收环境不一致，请在当前部署版本重新取证"
    )


def test_named_scenarios_name_missing_and_mismatched_required_results():
    task = _contract_task({"anonymous-denial": 401, "legacy-entry": 404})
    gap = ar.missing_evidence_reason(task)
    assert gap == "必验场景未提交实测值：persisted；必验场景实测值与预期不符：anonymous-denial"
    assert ar.missing_evidence_reason(_contract_task({"anonymous-denial": 403, "persisted": 0})) == (
        "必验场景实测值与预期不符：persisted"
    )


def test_exactly_one_valid_scenario_block_is_required_and_prose_cannot_fill_it():
    task = _contract_task({"anonymous-denial": 403, "persisted": False})
    report = task["result"]["report"]
    report["body"] = report["body"].replace('"persisted": false', '"persisted": true, "persisted": false')
    assert "格式错误" in ar.missing_evidence_reason(task)
    report["body"] = CAPTURED
    assert "需要一份完整" in ar.missing_evidence_reason(task)
