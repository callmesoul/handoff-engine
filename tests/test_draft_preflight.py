"""发单预检的回归测试：可脚本化场景不得落成人工业证据门禁。"""
from __future__ import annotations

import pytest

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


def _large_draft() -> dict:
    draft = _draft(scenarios={}, require=False)
    draft["requirement"] = "\n\n".join(
        f"## {i}. 独立业务目标{i}\n" + "要求 " * 600 for i in range(1, 9)
    )
    return draft


def test_obvious_large_task_is_rejected_with_split_guidance():
    draft = _large_draft()
    errors = preflight(draft)
    assert errors
    assert "疑似大任务" in errors[0]
    assert "拆成多个可独立验收的小任务" in errors[0]
    assert "split_exception" in errors[0]


@pytest.mark.parametrize(("length", "headings", "blocked"), [
    (7999, 8, False), (8000, 7, False), (8000, 8, True),
    (11999, 0, False), (12000, 0, True),
])
def test_large_task_text_thresholds_independently(length, headings, blocked):
    prefix = "## Topic\n" * headings
    draft = _draft(scenarios={}, require=False)
    draft["requirement"] = prefix + "x" * (length - len(prefix))
    assert bool(preflight(draft)) is blocked


def test_large_task_many_manual_scenarios_is_rejected():
    draft = _large_draft()
    draft["requirement"] = "较短需求"
    draft["require_business_evidence"] = True
    draft["acceptance"]["evidence_scenarios"] = {
        f"scenario-{i}": {"owner": "backend", "expected": True} for i in range(8)
    }
    errors = preflight(draft)
    assert errors
    assert "疑似大任务" in errors[0]


def test_explicit_atomic_exception_allows_large_draft():
    draft = _large_draft()
    draft["split_exception"] = "单个数据库原子迁移，无法拆成可独立验收的子单"
    assert preflight(draft) == []  # 预览阶段只验证理由。
    assert preflight(draft, split_exception_confirmed=False)
    assert preflight(draft, split_exception_confirmed=True) == []


@pytest.mark.parametrize("reason", [None, "  ", "ok", "!" * 12, "x" * 501])
def test_invalid_atomic_exception_does_not_bypass_large_task_check(reason):
    draft = _large_draft()
    draft["split_exception"] = reason
    assert preflight(draft, split_exception_confirmed=True)


def test_large_task_gate_applies_to_other_target_repos():
    draft = _large_draft()
    draft["target"] = {"repo": "other/service"}
    errors = preflight(draft)
    assert errors
    assert "疑似大任务" in errors[0]
