"""发单预检的回归测试：可脚本化场景不得落成人工业证据门禁。"""
from __future__ import annotations

from handoff.draft_preflight import preflight


def _draft(*, scenarios: dict, require: bool, checks: list | None = None) -> dict:
    return {
        "require_business_evidence": require,
        "acceptance": {
            "checks": checks or [],
            "evidence_scenarios": scenarios,
        },
    }


def test_scripted_scenario_as_manual_evidence_is_rejected():
    errors = preflight(_draft(
        scenarios={"small-payable": {"expected": True}},
        require=True,
    ))
    assert errors
    assert "small-payable" in errors[0]
    assert "dev-evidence-host-payout" in errors[0]


def test_scripted_scenario_as_blocking_check_is_allowed():
    checks = [{
        "id": "host-evidence",
        "type": "repo_script",
        "repo": "lunaXtech/dropspot-api",
        "name": "dev-evidence-host-payout",
        "severity": "blocking",
    }]
    assert preflight(_draft(scenarios={}, require=False, checks=checks)) == []


def test_double_gate_is_rejected():
    checks = [{
        "id": "inbox-evidence",
        "type": "repo_script",
        "repo": "lunaXtech/dropspot-api",
        "name": "dev-evidence-notification-inbox",
        "severity": "blocking",
    }]
    errors = preflight(_draft(
        scenarios={"sse-targeted": {"expected": True}},
        require=True,
        checks=checks,
    ))
    assert errors
    assert "双门禁" in errors[0]


def test_unknown_scenario_is_left_to_manual_judgment():
    # B 类场景（必须人看）不拦：预检只管已登记脚本覆盖的场景。
    assert preflight(_draft(
        scenarios={"ui-look-and-feel": {"expected": True}},
        require=True,
    )) == []


def test_scenario_without_gate_yet_prompts_for_blocking_check():
    errors = preflight(_draft(
        scenarios={"missing-bank-details": {"expected": True}},
        require=False,
    ))
    assert errors
    assert "acceptance.checks" in errors[0]


def test_alias_is_not_claimed_as_script_coverage():
    # 报告级别的别名不是脚本实际输出的 check 名，不能凭名字断言已覆盖。
    assert preflight(_draft(
        scenarios={"qa-fixture-rebuilt": {"expected": True}},
        require=True,
    )) == []


def test_other_target_repo_is_not_affected():
    draft = _draft(scenarios={"small-payable": {"expected": True}}, require=True)
    draft["target"] = {"repo": "other/service"}
    assert preflight(draft) == []


def test_bare_api_path_is_rejected():
    draft = _draft(scenarios={}, require=False)
    draft["requirement"] = "新增 POST /v1/spotReview/detail 接口"
    errors = preflight(draft)
    assert errors
    assert "/api/v1/spotReview/detail" in errors[0]


def test_api_prefixed_path_is_allowed():
    draft = _draft(scenarios={}, require=False)
    draft["requirement"] = "新增 POST /api/v1/spotReview/detail 接口"
    draft["acceptance"]["checks"] = [{
        "id": "contract",
        "type": "openapi",
        "url": "{base_url}/api/v1/spotReview/detail",
        "expect_jsonpath": [{"path": "$.paths['/api/v1/spotReview/detail']"}],
    }]
    assert preflight(draft) == []


def test_bare_api_path_in_acceptance_is_rejected():
    draft = _draft(scenarios={}, require=False, checks=[{
        "id": "contract",
        "type": "openapi",
        "expect_jsonpath": [{"path": "$.paths['/v1/spotReview/detail']"}],
    }])
    errors = preflight(draft)
    assert errors
    assert "/api/v1/spotReview/detail" in errors[0]


def test_replacement_old_may_quote_bare_path():
    draft = _draft(scenarios={}, require=False)
    draft["requirement_replacements"] = [{
        "old": "POST /v1/spotReview/detail",
        "new": "POST /api/v1/spotReview/detail",
    }]
    assert preflight(draft) == []
