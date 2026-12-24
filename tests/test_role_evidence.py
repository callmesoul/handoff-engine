"""Explicit backend/frontend evidence assignment and same-SHA merge contracts."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator, ValidationError

from handoff import acceptance_report as ar
from handoff import evidence, schema
from handoff.errors import SchemaError


SHA = "a" * 40
OLD_SHA = "b" * 40
CONFIG = SimpleNamespace(root=".")


def _scenarios():
    return {
        "api-auth": {"expected": 200, "owner": "backend"},
        "api-detail": {"expected": "pending", "owner": "backend"},
        "web-detail": {
            "expected": "shown", "owner": "frontend", "depends_on": ["api-auth", "api-detail"],
        },
        "web-static": {"expected": True, "owner": "frontend", "depends_on": []},
    }


def _acceptance(scenarios=None):
    return {"evidence_scenarios": _scenarios() if scenarios is None else scenarios}


def _task(scenarios=None, *, attempt=2, sha=SHA):
    return {
        "id": "ho-role-test", "attempt": attempt, "status": "deployed",
        "require_business_evidence": True,
        "acceptance": _acceptance(scenarios),
        "deployment": {"observed_sha": sha},
        "result": {},
        "target": {"role": "backend"},
    }


def _block(actuals, *, sha=SHA):
    payload = json.dumps({"observed_sha": sha, "scenarios": actuals}, ensure_ascii=False)
    return "# 实测记录\n真实接口响应已记录，下面是本轮观测。\n```handoff-evidence\n" + payload + "\n```\n"


def _set_report(task, report):
    task["result"]["report"] = report


@pytest.mark.parametrize("require_owners,ok", [(False, True), (True, True)])
def test_complete_explicit_assignment_is_valid(require_owners, ok):
    assert ar.has_assigned_scenarios(_task()) is True
    assert ar.scenario_assignment_errors(_acceptance(), require_owners=require_owners) == []
    ar.validate_scenario_owners(_acceptance(), require_owners=require_owners)


def test_legacy_without_markers_remains_valid_unless_policy_requires_owners():
    acceptance = _acceptance({"s": {"expected": 200}})
    task = _task(acceptance["evidence_scenarios"])
    assert ar.has_assigned_scenarios(task) is False
    assert ar.scenario_assignment_errors(acceptance) == []
    assert ar.scenario_assignment_errors(acceptance, require_owners=True)
    with pytest.raises(SchemaError):
        ar.validate_scenario_owners(acceptance, require_owners=True)


@pytest.mark.parametrize(
    "scenarios,needle",
    [
        ({"b": {"expected": 1, "owner": "backend"}, "f": {"expected": 2}}, ".owner"),
        ({"b": {"expected": 1, "owner": "mobile"}}, ".owner"),
        ({"b": {"expected": 1, "owner": "backend", "depends_on": []}}, ".depends_on"),
        ({"f": {"expected": 1, "owner": "frontend"}}, ".depends_on"),
        ({"f": {"expected": 1, "owner": "frontend", "depends_on": ["absent"]}}, "depends_on"),
        ({"o": {"expected": 1}, "f": {"expected": 1, "owner": "frontend", "depends_on": ["o"]}}, "depends_on"),
        ({"b": {"expected": 1, "owner": "backend"},
          "f": {"expected": 1, "owner": "frontend", "depends_on": ["missing"]}}, "depends_on"),
        ({"b": {"expected": 1, "owner": "backend"},
          "f": {"expected": 1, "owner": "frontend", "depends_on": ["b", "b"]}}, "depends_on"),
        ({"b": {"expected": 1, "owner": "backend"}, "d": {"expected": 1, "depends_on": ["b"]}}, ".owner"),
    ],
)
def test_invalid_role_graphs_are_rejected_with_field_diagnostic(scenarios, needle):
    errors = ar.scenario_assignment_errors(_acceptance(scenarios))
    assert errors and any(needle in error for error in errors), errors


def test_schema_validator_is_structural_and_semantics_remain_helper_owned():
    root = Path(__file__).resolve().parents[1] / "src" / "handoff" / "schemas" / "task.schema.json"
    document = json.loads(root.read_text(encoding="utf-8"))
    validator = Draft202012Validator({"$ref": "#/$defs/acceptance", "$defs": document["$defs"]})
    validator.validate({"environment": "dev", "checks": [], **_acceptance()})
    validator.validate({"environment": "dev", "checks": [], **_acceptance({"b": {"expected": 1}})})
    for bad in (
        _acceptance({"b": {"expected": 1, "owner": "mobile"}}),
        _acceptance({"b": {"expected": 1, "owner": "backend", "extra": True}}),
        _acceptance({"f": {"expected": 1, "owner": "frontend", "depends_on": "b"}}),
        _acceptance({"b": {"expected": 1, "owner": "backend"},
                     "f": {"expected": 1, "owner": "frontend", "depends_on": ["b", "b"]}}),
    ):
        with pytest.raises(ValidationError):
            validator.validate(bad)
    # Dependencies on roles/backend requiredness are semantic, not JSON Schema conditionals.
    assert schema.evidence_scenario_errors(_acceptance({"b": {"expected": 1, "owner": "backend", "depends_on": []}}))
    report_schema = document["$defs"]["result"]["properties"]["report"]
    contribution = report_schema["properties"]["contributions"]
    assert report_schema["additionalProperties"] is False
    assert contribution["additionalProperties"] is False
    for role in ar.ROLES:
        item = contribution["properties"][role]
        assert set(item["required"]) == {"attempt", "observed_sha", "body"}
        assert item["additionalProperties"] is False


def test_role_parser_keeps_real_values_for_gate_but_rejects_bad_structure():
    actuals, error = evidence.parse_role_observations(
        _block({"api-auth": True, "api-detail": "unexpected"}),
        _acceptance()["evidence_scenarios"], SHA,
    )
    assert error is None and actuals == {"api-auth": True, "api-detail": "unexpected"}
    for bad in (
        _block({"api-auth": 200}, sha=OLD_SHA),
        _block({"ghost": 1}),
        _block({"api-auth": [200]}),
        "没有围栏的普通描述",
        _block({"api-auth": 200}) + _block({"api-auth": 200}),
        "```handoff-evidence\n{bad json}\n```\n",
        "```handoff-evidence\n{\"observed_sha\":\"" + SHA + "\",\"scenarios\":{},\"extra\":1}\n```\n",
        "```handoff-evidence\n{\"observed_sha\":\"" + SHA + "\",\"scenarios\":{\"api-auth\":1,\"api-auth\":2}}\n```\n",
    ):
        parsed, reason = evidence.parse_role_observations(bad, _acceptance()["evidence_scenarios"], SHA)
        assert parsed is None and reason


def test_partial_and_corrective_role_submissions_merge_and_recalculate_readiness():
    task = _task()
    _set_report(task, ar.from_role_submission(
        task, _block({"api-auth": 500, "api-detail": "pending"}), CONFIG, "backend"
    ))
    # A wrong real value is retained for the gate rather than rejected on write.
    reason = ar.missing_evidence_reason(task)
    assert "后端必验场景实测值与预期不符：api-auth" in reason
    assert "前端必验场景未提交实测值：web-detail、web-static" in reason
    assert ar.ready_frontend_scenario_ids(task, SHA) == ["web-static"]
    assert ar.pending_frontend_scenario_ids(task, SHA) == ["web-static"]

    _set_report(task, ar.from_role_submission(task, _block({"api-auth": 200, "api-detail": "pending"}), CONFIG, "backend"))
    # Correction replaces own facts, and earlier facts remain in the same role contribution.
    assert ar.pending_frontend_scenario_ids(task, SHA) == ["web-detail", "web-static"]
    _set_report(task, ar.from_role_submission(task, _block({"api-auth": 200}), CONFIG, "backend"))
    assert ar.pending_frontend_scenario_ids(task, SHA) == ["web-detail", "web-static"]

    _set_report(task, ar.from_role_submission(task, _block({"web-detail": "shown"}), CONFIG, "frontend"))
    assert ar.ready_frontend_scenario_ids(task, SHA) == ["web-detail", "web-static"]
    assert ar.pending_frontend_scenario_ids(task, SHA) == ["web-static"]
    assert "前端必验场景未提交实测值：web-static" in ar.missing_evidence_reason(task)

    # Frontend may correct its own value; dependencies stay satisfied and the gate diagnoses it.
    _set_report(task, ar.from_role_submission(task, _block({"web-detail": "hidden"}), CONFIG, "frontend"))
    # A real mismatch is diagnosed, not mistaken for missing evidence; only
    # the still-unobserved independent scenario remains pending.
    assert ar.pending_frontend_scenario_ids(task, SHA) == ["web-static"]
    assert "前端必验场景实测值与预期不符：web-detail" in ar.missing_evidence_reason(task)
    _set_report(task, ar.from_role_submission(task, _block({"web-detail": "shown"}), CONFIG, "frontend"))
    _set_report(task, ar.from_role_submission(task, _block({"web-static": True}), CONFIG, "frontend"))
    assert ar.ready_frontend_scenario_ids(task, SHA) == ["web-detail", "web-static"]
    assert ar.pending_frontend_scenario_ids(task, SHA) == []
    assert ar.missing_evidence_reason(task) is None


def test_frontend_cannot_submit_before_matching_backend_dependencies_and_cannot_impersonate():
    task = _task()
    with pytest.raises(SchemaError):
        ar.from_role_submission(task, _block({"web-detail": "shown"}), CONFIG, "frontend")
    with pytest.raises(SchemaError, match="不属于本角色"):
        ar.from_role_submission(task, _block({"api-auth": 200}), CONFIG, "frontend")
    with pytest.raises(SchemaError, match="不属于本角色"):
        ar.from_role_submission(task, _block({"web-static": True}), CONFIG, "backend")
    _set_report(task, ar.from_role_submission(task, _block({"api-auth": 200}), CONFIG, "backend"))
    # web-detail still depends on missing api-detail, while dependency-free web-static is allowed.
    _set_report(task, ar.from_role_submission(task, _block({"web-static": True}), CONFIG, "frontend"))
    assert ar.pending_frontend_scenario_ids(task, SHA) == []
    assert ar.ready_frontend_scenario_ids(task, SHA) == ["web-static"]


def test_previous_attempt_or_previous_sha_is_ignored_wholesale():
    task = _task(attempt=1, sha=OLD_SHA)
    _set_report(task, ar.from_role_submission(
        task, _block({"api-auth": 200, "api-detail": "pending"}, sha=OLD_SHA), CONFIG, "backend"
    ))
    _set_report(task, ar.from_role_submission(task, _block({"web-static": True}, sha=OLD_SHA), CONFIG, "frontend"))
    task["attempt"], task["deployment"]["observed_sha"] = 2, SHA
    assert ar.missing_evidence_reason(task)
    assert ar.ready_frontend_scenario_ids(task, SHA) == ["web-static"]
    assert ar.pending_frontend_scenario_ids(task, SHA) == ["web-static"]
    _set_report(task, ar.from_role_submission(task, _block({"api-auth": 200}), CONFIG, "backend"))
    assert "后端必验场景未提交实测值：api-detail" in ar.missing_evidence_reason(task)
    assert ar.ready_frontend_scenario_ids(task, SHA) == ["web-static"]
    assert ar.pending_frontend_scenario_ids(task, SHA) == ["web-static"]
    with pytest.raises(SchemaError, match="observed_sha"):
        ar.from_role_submission(task, _block({"api-detail": "pending"}, sha=OLD_SHA), CONFIG, "backend")


def test_unsplit_or_forged_combined_body_never_counts_as_role_contributions():
    task = _task()
    unsplit = {"attempt": 2, "source": "submitted", "body": _block({
        "api-auth": 200, "api-detail": "pending", "web-detail": "shown", "web-static": True,
    })}
    _set_report(task, unsplit)
    assert "缺少 contributions" in ar.missing_evidence_reason(task)
    assert ar.ready_frontend_scenario_ids(task, SHA) == ["web-static"]
    _set_report(task, ar.from_role_submission(task, _block({"api-auth": 200, "api-detail": "pending"}), CONFIG, "backend"))
    # Editing only the convenience combined body cannot inject another role's trusted facts.
    task["result"]["report"]["body"] = _block({
        "api-auth": 200, "api-detail": "pending", "web-detail": "shown", "web-static": True,
    })
    assert ar.ready_frontend_scenario_ids(task, SHA) == ["web-detail", "web-static"]
    assert ar.pending_frontend_scenario_ids(task, SHA) == ["web-detail", "web-static"]
    assert ar.missing_evidence_reason(task)


def test_assigned_from_runner_never_raises_and_preserves_only_valid_prior_contribution():
    task = _task()
    for output in ({}, {"report": "not markdown"}, {"report": _block({"web-static": True})}):
        assert ar.from_runner(task, output, CONFIG) is None
    _set_report(task, ar.from_role_submission(task, _block({"api-auth": 200}), CONFIG, "backend"))
    prior = task["result"]["report"]
    assert ar.from_runner(task, {"report": _block({"web-static": True})}, CONFIG) == prior
    assert ar.from_runner(task, {"report": _block({"api-auth": 200, "web-detail": "shown"})}, CONFIG) == prior
    merged = ar.from_runner(task, {"report": _block({"api-detail": "pending"})}, CONFIG)
    assert merged["source"] == "runner"
    assert ar.ready_frontend_scenario_ids({**task, "result": {"report": merged}}, SHA) == ["web-detail", "web-static"]
    # A valid frontend contribution survives a later backend runner refresh on the same attempt/SHA.
    _set_report(task, {**merged, "report": {**merged, "source": "submitted"}})
    _set_report(task, ar.from_role_submission(task, _block({"web-static": True}), CONFIG, "frontend"))
    refreshed = ar.from_runner(task, {"report": _block({"api-auth": 201})}, CONFIG)
    assert "backend" in refreshed["contributions"] and "frontend" in refreshed["contributions"]
    assert "web-static" in refreshed["body"]
    # The refreshed wrong backend fact blocks web-detail but does not erase observed web-static.
    _set_report(task, refreshed)
    assert ar.ready_frontend_scenario_ids(task, SHA) == ["web-static"]
    assert ar.pending_frontend_scenario_ids(task, SHA) == []


def test_missing_reason_diagnoses_blocked_and_mismatched_roles_together():
    task = _task()
    _set_report(task, ar.from_role_submission(
        task, _block({"api-auth": 500, "api-detail": "pending"}), CONFIG, "backend"
    ))
    reason = ar.missing_evidence_reason(task)
    assert "api-auth" in reason and "api-detail" not in reason.split("不符：")[1].split("；")[0]
    assert "受后端依赖阻塞" in reason and "web-detail" in reason
    assert "web-static" not in reason.split("受后端依赖阻塞：")[1].split("；")[0]
    _set_report(task, ar.from_role_submission(task, _block({"web-static": False}), CONFIG, "frontend"))
    reason = ar.missing_evidence_reason(task)
    assert "前端场景受后端依赖阻塞" in reason
    assert "前端必验场景实测值与预期不符：web-static" in reason
    # A calibrated frontend observation cannot unblock a scenario whose dependency mismatches.
    assert ar.pending_frontend_scenario_ids(task, SHA) == []
    assert ar.ready_frontend_scenario_ids(task, SHA) == ["web-static"]


def test_no_report_yet_still_announces_only_dependency_free_frontend_scenarios():
    task = _task()
    assert ar.current_report(task) is None
    assert ar.ready_frontend_scenario_ids(task, SHA) == ["web-static"]
    assert ar.pending_frontend_scenario_ids(task, SHA) == ["web-static"]
    scenarios = {
        "web-independent": {"owner": "frontend", "expected": "done", "depends_on": [], "required": False},
        "web-required": {"owner": "frontend", "expected": True, "depends_on": []},
        "web-blocked": {"owner": "frontend", "expected": True, "depends_on": ["api-auth"]},
        "api-auth": {"owner": "backend", "expected": 200},
    }
    task = _task(scenarios)
    assert ar.ready_frontend_scenario_ids(task, SHA) == ["web-required"]
    assert ar.pending_frontend_scenario_ids(task, SHA) == ["web-required"]
    # Deliver writes an engine summary before requesting evidence; it is never
    # trusted as observations, but also cannot suppress dependency-free work.
    _set_report(task, {"attempt": 2, "source": "engine", "body": "验收流程自动生成：待补证据。"})
    assert ar.ready_frontend_scenario_ids(task, SHA) == ["web-required"]
    assert ar.pending_frontend_scenario_ids(task, SHA) == ["web-required"]
    _set_report(task, {"attempt": 2, "source": "unexpected", "body": _block({"api-auth": 200, "web-required": True})})
    assert ar.ready_frontend_scenario_ids(task, SHA) == ["web-required"]
    assert ar.pending_frontend_scenario_ids(task, SHA) == ["web-required"]


def test_instructions_are_role_scoped_and_frontend_names_submission_cli():
    task = _task()
    backend = ar.scenario_instructions(task)
    assert "仅列出 backend" in backend and "api-auth" in backend and "web-detail" not in json.loads(
        backend.split("：\n", 1)[1].split("\n", 1)[0]
    )
    assert "submit-evidence ho-role-test --attempt 2 --role frontend" in backend
    task["target"]["role"] = "frontend"
    frontend = ar.scenario_instructions(task)
    assert "仅列出 frontend" in frontend
    listed = json.loads(frontend.split("：\n", 1)[1].split("\n", 1)[0])
    assert set(listed) == {"web-detail", "web-static"}
    assert "submit-evidence ho-role-test --attempt 2 --role frontend" in frontend
    legacy = _task({"s": {"expected": 200}})
    legacy["target"]["role"] = "frontend"
    assert "约定的验收场景" in ar.scenario_instructions(legacy)
    assert "submit-evidence" not in ar.scenario_instructions(legacy)
