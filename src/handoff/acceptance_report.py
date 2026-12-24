"""Shared, attempt-scoped acceptance reports; never read another repository here."""

from __future__ import annotations

import json
import re

from . import evidence
from .errors import GateError, SchemaError
from .sanitize import redact
from .secrets import redact_task_secrets

DEFAULT_INSTRUCTIONS = (
    "说明本次交付的结论、支撑证据（含适用的时间或版本）及未验证项；"
    "逐条回答需求中要求前端核实的问题。只提供可在交接仓共享的脱敏内容。"
)
MAX_LENGTH = 12_000
AWAITING_BUSINESS_EVIDENCE = "awaiting_business_evidence"
AWAITING_MESSAGE = "自动检查通过，待补证据"
ROLES = ("backend", "frontend")

_SENSITIVE_HEADER = re.compile(
    r"(?im)\b(?:set-cookie|cookie|authorization|proxy-authorization)[\"']?[^\S\r\n]*[:=][^\r\n]+"
)
_URL_SUFFIX = re.compile(r"(?i)(https?://[^\s<>\"'`\])?#]+)[?#][^\s<>\"'`\])]+")

# Reject obvious reference-only replies, without pretending to validate the diagnosis.
_POINTER = re.compile(
    r"(?i)(?:<https?://[^\s>]+>|https?://[^\s]+|\[[^\]\n]+\]\([^)\n]+\)"
    r"|[\w./\\:-]+\.(?:md|txt|pdf|docx|html))"
)
_POINTER_PREFIX = re.compile(r"(?i)^(?:报告(?:正文)?[：:]\s*|详见\s*|参见\s*|见\s*|see\s+|report:\s*)+")
_PLACEHOLDERS = frozenset({"附件", "pr", "报告", "共享验收报告", "[redacted sensitive header]", "[redacted_secret]"})


def _has_body(body: str) -> bool:
    for line in body.splitlines():
        text = line.strip().strip("#-*` ")
        text = _POINTER_PREFIX.sub("", text).strip("`。；; ")
        if text and not _POINTER.fullmatch(text) and text.casefold() not in _PLACEHOLDERS:
            return True
    return False


def for_new_task(acceptance: dict, source: dict, target: dict) -> dict:
    if not isinstance(acceptance, dict):
        raise SchemaError("acceptance 必须是对象")
    result = dict(acceptance)
    if source.get("role") == "frontend" and target.get("role") == "backend":
        result.setdefault("report", DEFAULT_INSTRUCTIONS)
    return result


def _acceptance(task: dict) -> dict:
    value = task.get("acceptance")
    return value if isinstance(value, dict) else {}


def _scenarios_of(task: dict) -> dict:
    value = _acceptance(task).get("evidence_scenarios")
    return value if isinstance(value, dict) else {}


def has_assigned_scenarios(task: dict) -> bool:
    """Whether the task uses the explicit role workflow (legacy tasks stay false)."""
    return any(
        isinstance(spec, dict) and ("owner" in spec or "depends_on" in spec)
        for spec in _scenarios_of(task).values()
    )


def scenario_assignment_errors(acceptance: dict, *, require_owners: bool = False) -> list[str]:
    """Validate the optional owner/dependency graph without disturbing legacy tasks."""
    if not isinstance(acceptance, dict):
        return []
    scenarios = acceptance.get("evidence_scenarios")
    if not isinstance(scenarios, dict):
        return []
    new_mode = any(
        isinstance(spec, dict) and ("owner" in spec or "depends_on" in spec)
        for spec in scenarios.values()
    )
    if not new_mode and not require_owners:
        return []
    errors: list[str] = []
    for scenario_id, spec in scenarios.items():
        if not isinstance(spec, dict):
            continue  # structural schema owns this failure
        where = f"acceptance.evidence_scenarios.{scenario_id}"
        owner = spec.get("owner")
        if owner not in ROLES:
            errors.append(f"{where}.owner: 必须显式指定为 backend 或 frontend")
        if "depends_on" not in spec:
            if owner == "frontend":
                errors.append(f"{where}.depends_on: frontend 场景必须显式声明后端必验依赖（无依赖写 []）")
            continue
        if owner != "frontend":
            errors.append(f"{where}.depends_on: 仅 owner=frontend 的场景可以声明后端依赖")
        deps = spec.get("depends_on")
        if not isinstance(deps, list) or any(not isinstance(dep, str) for dep in deps):
            errors.append(f"{where}.depends_on: 必须是场景 ID 字符串数组")
            continue
        seen: set[str] = set()
        for dep in deps:
            if dep in seen:
                errors.append(f"{where}.depends_on: 重复的后端依赖 {dep!r}")
                continue
            seen.add(dep)
            dep_spec = scenarios.get(dep)
            if not isinstance(dep_spec, dict):
                errors.append(f"{where}.depends_on: 依赖 {dep!r} 不是已约定的场景")
            elif dep_spec.get("owner") != "backend":
                errors.append(f"{where}.depends_on: 依赖 {dep!r} 必须是 owner=backend 的场景")
            elif dep_spec.get("required", True) is not True:
                errors.append(f"{where}.depends_on: 依赖 {dep!r} 必须是后端必验场景")
    return errors


def validate_scenario_owners(acceptance: dict, *, require_owners: bool = False) -> None:
    """Raise SchemaError when explicit ownership/dependency semantics are invalid."""
    errors = scenario_assignment_errors(acceptance, require_owners=require_owners)
    if errors:
        raise SchemaError(f"验收场景归属语义校验失败（{len(errors)} 处）", errors=errors)


def current_report(task: dict) -> dict | None:
    report = (task.get("result") or {}).get("report")
    if not isinstance(report, dict) or not task.get("attempt") or report.get("attempt") != task["attempt"]:
        return None
    body = report.get("body")
    return report if isinstance(body, str) and len(body) <= MAX_LENGTH and _has_body(body) else None


# Older engine reports had only this heading, without a structured source.
AUTO_MARKER = "验收流程自动生成"

_SHA40 = re.compile(r"\b[0-9a-f]{40}\b")


def is_auto_generated(report: dict | None) -> bool:
    """这份报告是不是验收流程自动生成的（而非后端提交的）。"""
    if not isinstance(report, dict):
        return False
    source = report.get("source")
    if source is not None:
        return source == "engine"
    body = report.get("body")
    if not isinstance(body, str):
        return False
    lines = body.splitlines()
    return bool(lines) and AUTO_MARKER in lines[0]


def _report_shas(report: dict) -> set[str]:
    body = report.get("body")
    return set(_SHA40.findall(body)) if isinstance(body, str) else set()


def is_stale(task: dict, report: dict) -> bool:
    """报告是否与任务单当前验收事实矛盾（陈旧）。

    报告里出现的 40 位 SHA 若**不包含本次观测到的 SHA**，说明它是更早一轮验收
    留下的：报告说的版本和这次实际验的版本对不上，继续拿它当「本轮报告」会误导
    前端核对。目标/基线 SHA 通常也出现在报告里，所以不能用「有交集」判新——
    必须看本次观测版本在不在。
    """
    claimed = _report_shas(report)
    if not claimed:
        return False
    deployment = task.get("deployment") or {}
    observed = deployment.get("observed_sha")
    if not isinstance(observed, str) or len(observed) != 40:
        return False
    return observed not in claimed


def needs_refresh(task: dict) -> bool:
    """Regenerate engine summaries, not attributed evidence from the current attempt."""
    report = current_report(task)
    if report is None or is_auto_generated(report):
        return True
    # Keep the legacy stale-SHA fallback only for unmarked reports. For reports with
    # provenance, a SHA in prose can refer to something other than the observed deploy.
    return report.get("source") is None and is_stale(task, report)


def needs_business_evidence(task: dict) -> bool:
    """本轮是否仍然缺业务证据（**只看到场与来源，不看内容质量**）。

    这里是结构性判据：报告在不在、是不是本轮 attempt、来源可信不可信。
    内容够不够（有没有真实观测、有没有自认拿不到）由
    `lacks_observed_evidence` 判断，两者分开是因为用途不同：

    - 结构性判据用于 schema 的语义校验和状态机防线：它必须稳定、可解释，
      不该因为正文措辞而让历史数据突然「不合法」。
    - 内容判据用于 deliver 的放行决定：它面对的是新写出来的报告，措辞灵活。

    早期把两者合成一个函数，结果 schema 开始按正文措辞拒绝任务单，
    连「来源正确但正文是占位符」这种测试夹具都被判非法。
    """
    if task.get("require_business_evidence") is not True:
        return False
    report = current_report(task)
    # Pre-provenance reports may have been generated by either writer. They are readable,
    # but never qualify as evidence for an opt-in task.
    return not report or report.get("source") not in ("runner", "submitted")


def has_environment_evidence(body: str) -> bool:
    """Compatibility check for reports without task-declared scenario assertions."""
    return evidence.legacy_gap(body or "") is None


def scenario_instructions(task: dict) -> str:
    scenarios = _scenarios_of(task)
    if not scenarios:
        return ""
    if not has_assigned_scenarios(task):
        return (
            "约定的验收场景（required 缺省为 true）：\n" + json.dumps(scenarios, ensure_ascii=False) + "\n"
            "若已在部署环境实际验证，报告追加一个 Markdown 围栏 handoff-evidence，内容为 JSON 对象，"
            "包含 observed_sha（实测的完整版本 SHA）和 scenarios（场景 ID 到 JSON 标量实测值的映射）。"
            "只写实际取到的值；未实测的场景要说明原因，不要把预期复制成实测，不要用构建 SHA 代替观测 SHA。"
        )

    role = (task.get("target") or {}).get("role")
    if role not in ROLES:
        role = "backend"
    own = {
        scenario_id: spec
        for scenario_id, spec in scenarios.items()
        if isinstance(spec, dict) and spec.get("owner") == role
    }
    attempt = task.get("attempt") if task.get("attempt") else "<N>"
    task_id = task.get("id") or "<task-id>"
    cli = f"handoffctl submit-evidence {task_id} --attempt {attempt} --role frontend --from-file <redacted.md>"
    block_rule = (
        "报告追加唯一一个 Markdown 围栏 handoff-evidence，内容为 JSON 对象，包含 observed_sha"
        "（实测完整版本 SHA）和 scenarios（只写本角色负责的场景 ID 到 JSON 标量实测值的映射）。"
        "只写实际取到的值；未实测的不要编造，可先提交已实测的部分，后续可补交或更正；"
        "不要用构建 SHA 代替观测 SHA，也不要提交另一角色的场景。"
    )
    if role == "backend":
        return (
            "约定的分角色验收场景（仅列出 backend 后端负责的场景；required 缺省为 true；"
            "frontend 场景请勿提交）：\n"
            + json.dumps(own, ensure_ascii=False)
            + "\n在执行器 report 字段写脱敏结论，并满足："
            + block_rule
            + "前端负责的场景不写入执行器 report，由前端在部署对齐且依赖就绪后使用 "
            + f"`{cli}` 提交，也不要代交。"
        )
    return (
        "约定的分角色验收场景（仅列出 frontend 前端负责的场景；required 缺省为 true）：\n"
        + json.dumps(own, ensure_ascii=False)
        + "\n前端场景必须在声明的后端依赖已有同 attempt、同 observed_sha 的预期匹配实测后，"
        "通过交接 CLI 提交脱敏 Markdown 正文：\n"
        + f"`{cli}`\n"
        + block_rule
    )


def _expected_matches(spec: dict, value) -> bool:
    if not isinstance(spec, dict) or "expected" not in spec:
        return False
    expected = spec["expected"]
    return type(value) is type(expected) and value == expected


def _dependency_issues(spec: dict, backend_actuals: dict, scenarios: dict) -> list[str]:
    deps = spec.get("depends_on", [])
    if not isinstance(deps, list):
        return ["依赖声明无效"]
    issues: list[str] = []
    for dep in deps:
        dep_spec = scenarios.get(dep)
        if (
            not isinstance(dep_spec, dict)
            or dep_spec.get("owner") != "backend"
            or dep_spec.get("required", True) is not True
        ):
            issues.append(f"{dep}（依赖定义无效）")
        elif dep not in backend_actuals:
            issues.append(f"{dep}（后端未提交）")
        elif not _expected_matches(dep_spec, backend_actuals[dep]):
            issues.append(f"{dep}（后端实测不符）")
    return issues


def _parse_one_contribution(task: dict, role: str, contribution, observed_sha: str, scenarios: dict):
    if not isinstance(contribution, dict):
        return None, None, f"{role} 分角色证据格式无效"
    attempt = task.get("attempt")
    if type(contribution.get("attempt")) is not int or contribution.get("attempt") != attempt:
        return None, None, f"{role} 分角色证据 attempt 与当前轮次不一致，已忽略"
    claimed = contribution.get("observed_sha")
    if not isinstance(claimed, str) or not _SHA40.fullmatch(claimed):
        return None, None, f"{role} 分角色证据缺少有效的 observed_sha，已忽略"
    if claimed != observed_sha:
        return None, None, f"{role} 分角色证据 observed_sha 与本次验收环境不一致，已忽略"
    body = contribution.get("body")
    if not isinstance(body, str) or len(body) > MAX_LENGTH or not _has_body(body):
        return None, None, f"{role} 分角色证据正文无效，已忽略"
    actuals, error = evidence.parse_role_observations(body, scenarios, observed_sha)
    if error:
        return None, None, f"{role} 分角色证据无效：{error}"
    wrong = sorted(
        scenario_id
        for scenario_id in actuals
        if not isinstance(scenarios.get(scenario_id), dict)
        or scenarios[scenario_id].get("owner") != role
    )
    if wrong:
        return None, None, f"{role} 分角色证据包含不属于本角色的场景：{'、'.join(wrong)}"
    normalized = {"attempt": attempt, "observed_sha": observed_sha, "body": body}
    return normalized, actuals, None


def _validated_contributions(task: dict, report: dict, observed_sha: str):
    """Return trusted role blocks, their parsed observations, and sanitized diagnostics."""
    scenarios = _scenarios_of(task)
    raw = report.get("contributions")
    if raw is None:
        return {}, {}, []
    if not isinstance(raw, dict):
        return {}, {}, ["分角色证据 contributions 格式无效"]
    contributions: dict[str, dict] = {}
    actuals_by_role: dict[str, dict] = {}
    problems: list[str] = []
    for name in raw:
        if name not in ROLES:
            problems.append(f"分角色证据含未约定的角色：{name}")
    for role in ROLES:
        if role not in raw:
            continue
        normalized, actuals, problem = _parse_one_contribution(task, role, raw[role], observed_sha, scenarios)
        if problem:
            problems.append(problem)
        else:
            contributions[role] = normalized
            actuals_by_role[role] = actuals
    return contributions, actuals_by_role, problems


def _role_report_body(role: str, sanitized: str, observed_sha: str, actuals: dict) -> str | None:
    """Keep sanitized prose, refreshing the block to include retained observations."""
    body = evidence.replace_role_observations(sanitized, observed_sha, actuals)
    if body is not None and len(body) <= MAX_LENGTH and _has_body(body):
        return body
    payload = json.dumps(
        {"observed_sha": observed_sha, "scenarios": {key: actuals[key] for key in sorted(actuals)}},
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    canonical = f"## {role} 场景实测证据\n\n```handoff-evidence\n{payload}\n```"
    return canonical if len(canonical) <= MAX_LENGTH and _has_body(canonical) else None


def _combined_body(attempt: int, observed_sha: str, actuals: dict) -> str | None:
    payload = json.dumps(
        {"observed_sha": observed_sha, "scenarios": {key: actuals[key] for key in sorted(actuals)}},
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    body = f"分角色验收实测证据（attempt {attempt}）\n\n```handoff-evidence\n{payload}\n```"
    return body if len(body) <= MAX_LENGTH and _has_body(body) else None


def report_evidence_gap(task: dict, body: str, *, observed_sha: str | None = None) -> str | None:
    """Check draft/report content only, independently of attempt and provenance."""
    scenarios = _scenarios_of(task)
    if scenarios:
        sha = observed_sha if observed_sha is not None else (task.get("deployment") or {}).get("observed_sha")
        return evidence.scenario_gap(body, scenarios, sha)
    return evidence.legacy_gap(body)


def _assigned_missing_reason(task: dict, report: dict, observed_sha: str | None) -> str | None:
    assignment = scenario_assignment_errors(_acceptance(task))
    if assignment:
        return "验收场景归属配置无效：" + "；".join(assignment)
    observed = observed_sha if observed_sha is not None else (task.get("deployment") or {}).get("observed_sha")
    if not isinstance(observed, str) or not _SHA40.fullmatch(observed):
        return "分角色证据验收缺少有效的实测 observed_sha，不能核对本轮证据"
    raw = report.get("contributions")
    if raw is None:
        return "本轮分角色业务证据缺少 contributions，不能使用未分角色的旧报告"
    contributions, actuals_by_role, problems = _validated_contributions(task, report, observed)
    scenarios = _scenarios_of(task)
    gaps: list[str] = list(problems)
    backend = actuals_by_role.get("backend") or {}
    frontend = actuals_by_role.get("frontend") or {}

    missing_backend: list[str] = []
    mismatched_backend: list[str] = []
    missing_frontend: list[str] = []
    mismatched_frontend: list[str] = []
    blocked: list[str] = []
    for scenario_id, spec in scenarios.items():
        if not isinstance(spec, dict):
            continue
        owner = spec.get("owner")
        required = spec.get("required", True)
        if owner == "backend":
            if required is not True:
                continue
            if scenario_id not in backend:
                missing_backend.append(scenario_id)
            elif not _expected_matches(spec, backend[scenario_id]):
                mismatched_backend.append(scenario_id)
        elif owner == "frontend":
            issues = _dependency_issues(spec, backend, scenarios)
            if issues:
                blocked.append(f"{scenario_id}（{'、'.join(issues)}）")
            if required is not True:
                continue
            if scenario_id not in frontend:
                missing_frontend.append(scenario_id)
            elif not _expected_matches(spec, frontend[scenario_id]):
                mismatched_frontend.append(scenario_id)

    if missing_backend:
        gaps.append("后端必验场景未提交实测值：" + "、".join(missing_backend))
    if mismatched_backend:
        gaps.append("后端必验场景实测值与预期不符：" + "、".join(mismatched_backend))
    if blocked:
        gaps.append("前端场景受后端依赖阻塞：" + "、".join(blocked))
    if missing_frontend:
        gaps.append("前端必验场景未提交实测值：" + "、".join(missing_frontend))
    if mismatched_frontend:
        gaps.append("前端必验场景实测值与预期不符：" + "、".join(mismatched_frontend))
    return "；".join(gaps) or None


def missing_evidence_reason(task: dict, *, observed_sha: str | None = None) -> str | None:
    """A single authoritative content decision and diagnostic for deliver and consumers."""
    assigned = has_assigned_scenarios(task)
    if task.get("require_business_evidence") is not True:
        return "分角色验收场景要求启用 require_business_evidence" if assigned else None
    report = current_report(task)
    if not report or report.get("source") not in ("runner", "submitted"):
        return "本轮没有交付方提交的证据报告"
    if assigned:
        return _assigned_missing_reason(task, report, observed_sha)
    return report_evidence_gap(task, report["body"], observed_sha=observed_sha)


def lacks_observed_evidence(task: dict) -> bool:
    return missing_evidence_reason(task) is not None


def _trailing_contributions(task: dict, observed_sha: str, prior_report: dict | None):
    if not prior_report or prior_report.get("source") not in ("runner", "submitted"):
        return {}, {}
    contributions, actuals_by_role, _problems = _validated_contributions(task, prior_report, observed_sha)
    return contributions, actuals_by_role


def from_role_submission(task: dict, raw: str, config, role: str) -> dict:
    """Persist one role's sanitized observations, merging valid same-attempt/SHA facts."""
    if role not in ROLES:
        raise SchemaError("分角色证据的 role 必须是 backend 或 frontend")
    if not has_assigned_scenarios(task):
        raise SchemaError("任务没有显式声明分角色验收场景，不能按角色补交证据")
    assignment = scenario_assignment_errors(_acceptance(task))
    if assignment:
        raise SchemaError(f"验收场景归属语义校验失败（{len(assignment)} 处）", errors=assignment)
    attempt = task.get("attempt")
    if type(attempt) is not int or attempt < 1:
        raise SchemaError("分角色证据必须属于已认领的当前 attempt")
    observed = (task.get("deployment") or {}).get("observed_sha")
    if not isinstance(observed, str) or not _SHA40.fullmatch(observed):
        raise SchemaError("当前任务缺少有效的实测 observed_sha，不能提交分角色证据")
    scenarios = _scenarios_of(task)
    sanitized = _redacted_body(raw, config, task)
    if sanitized is None:
        raise SchemaError(f"业务证据必须包含有效的脱敏正文（最多 {MAX_LENGTH} 字符），不能只提供链接或路径")
    actuals, error = evidence.parse_role_observations(sanitized, scenarios, observed)
    if error:
        raise SchemaError(error)
    wrong = sorted(
        scenario_id for scenario_id in actuals
        if not isinstance(scenarios.get(scenario_id), dict) or scenarios[scenario_id].get("owner") != role
    )
    if wrong:
        raise SchemaError(f"{role} 不能提交不属于本角色的场景：{'、'.join(wrong)}")

    prior_report = current_report(task)
    prior_contributions, prior_actuals = _trailing_contributions(task, observed, prior_report)
    merged = dict(prior_actuals.get(role) or {})
    merged.update(actuals)
    if role == "frontend":
        backend = prior_actuals.get("backend") or {}
        rejected = []
        for scenario_id in sorted(merged):
            spec = scenarios.get(scenario_id)
            if not isinstance(spec, dict):
                continue
            issues = _dependency_issues(spec, backend, scenarios)
            if issues:
                rejected.append(f"{scenario_id}（{'、'.join(issues)}）")
        if rejected:
            raise SchemaError("前端场景的后端依赖未满足，不能提交：" + "；".join(rejected))

    role_body = _role_report_body(role, sanitized, observed, merged)
    if role_body is None:
        raise SchemaError(f"{role} 分角色证据合并后超过 {MAX_LENGTH} 字符上限")
    contributions = {name: dict(value) for name, value in prior_contributions.items()}
    contributions[role] = {"attempt": attempt, "observed_sha": observed, "body": role_body}
    merged_by_role = dict(prior_actuals)
    merged_by_role[role] = merged
    combined_actuals: dict = {}
    for name in ROLES:
        if name in merged_by_role:
            combined_actuals.update(merged_by_role[name])
    body = _combined_body(attempt, observed, combined_actuals)
    if body is None:
        raise SchemaError(f"分角色证据合并后的共享报告超过 {MAX_LENGTH} 字符上限")
    return {"attempt": attempt, "source": "submitted", "body": body, "contributions": contributions}


def _partitioned_runner_result(task: dict, output: dict, config) -> dict | None:
    attempt = task.get("attempt")
    observed = (task.get("deployment") or {}).get("observed_sha")
    if (
        type(attempt) is not int
        or attempt < 1
        or not isinstance(observed, str)
        or not _SHA40.fullmatch(observed)
        or scenario_assignment_errors(_acceptance(task))
    ):
        return None
    prior_report = current_report(task)
    prior_contributions, prior_actuals = _trailing_contributions(task, observed, prior_report)
    scenarios = _scenarios_of(task)

    backend_merged = None
    sanitized = _redacted_body(output.get("report"), config, task) if isinstance(output, dict) else None
    if sanitized is not None:
        actuals, error = evidence.parse_role_observations(sanitized, scenarios, observed)
        if error is None:
            wrong = sorted(
                scenario_id for scenario_id in actuals
                if not isinstance(scenarios.get(scenario_id), dict)
                or scenarios[scenario_id].get("owner") != "backend"
            )
            if not wrong:
                candidate = dict(prior_actuals.get("backend") or {})
                candidate.update(actuals)
                body = _role_report_body("backend", sanitized, observed, candidate)
                if body is not None:
                    backend_merged = (body, candidate)

    # Invalid or missing runner evidence never destroys an earlier valid backend
    # contribution from the same attempt and deployment SHA.
    if backend_merged is None:
        return dict(prior_report) if prior_report is not None and "backend" in prior_contributions else None

    role_body, backend_actuals = backend_merged
    contributions = {name: dict(value) for name, value in prior_contributions.items()}
    contributions["backend"] = {"attempt": attempt, "observed_sha": observed, "body": role_body}
    merged_by_role = dict(prior_actuals)
    merged_by_role["backend"] = backend_actuals
    combined_actuals: dict = {}
    for name in ROLES:
        if name in merged_by_role:
            combined_actuals.update(merged_by_role[name])
    body = _combined_body(attempt, observed, combined_actuals)
    if body is None:
        return dict(prior_report) if prior_report is not None and "backend" in prior_contributions else None
    return {"attempt": attempt, "source": "runner", "body": body, "contributions": contributions}


def ready_frontend_scenario_ids(task: dict, observed_sha: str) -> list[str]:
    """Required frontend IDs whose backend dependencies are observed and expected-matching."""
    if not has_assigned_scenarios(task) or scenario_assignment_errors(_acceptance(task)):
        return []
    if not isinstance(observed_sha, str) or not _SHA40.fullmatch(observed_sha):
        return []
    report = current_report(task)
    if report is None or report.get("source") not in ("runner", "submitted"):
        # An engine summary is not evidence, but it must not suppress an
        # independent frontend scenario that needs no backend facts yet.
        actuals_by_role = {}
    else:
        _contributions, actuals_by_role, _problems = _validated_contributions(task, report, observed_sha)
    backend = actuals_by_role.get("backend") or {}
    scenarios = _scenarios_of(task)
    ready: list[str] = []
    for scenario_id, spec in scenarios.items():
        if not isinstance(spec, dict) or spec.get("owner") != "frontend" or spec.get("required", True) is not True:
            continue
        if not _dependency_issues(spec, backend, scenarios):
            ready.append(scenario_id)
    return sorted(ready)


def pending_frontend_scenario_ids(task: dict, observed_sha: str) -> list[str]:
    """Ready IDs without a submitted frontend observation at this SHA.

    A real observation that does not match expected still needs investigation,
    not another request to collect evidence that the frontend already supplied.
    """
    ready = ready_frontend_scenario_ids(task, observed_sha)
    if not ready:
        return []
    report = current_report(task)
    if report is None or report.get("source") not in ("runner", "submitted"):
        actuals_by_role = {}
    else:
        _contributions, actuals_by_role, _problems = _validated_contributions(task, report, observed_sha)
    frontend = actuals_by_role.get("frontend") or {}
    pending: list[str] = []
    for scenario_id in ready:
        if scenario_id in frontend:
            continue
        pending.append(scenario_id)
    return sorted(pending)


def _redacted_body(raw, config, task: dict) -> str | None:
    if not isinstance(raw, str) or len(raw) > MAX_LENGTH:
        return None
    body = redact_task_secrets(raw, config, task, include_agent_secrets=True)
    body = _SENSITIVE_HEADER.sub("[redacted sensitive header]", body)
    body = _URL_SUFFIX.sub(r"\1", body)
    body = redact(body).strip()
    return body if len(body) <= MAX_LENGTH and _has_body(body) else None


def from_submission(task: dict, raw: str, config) -> dict:
    body = _redacted_body(raw, config, task)
    if body is None:
        raise SchemaError(f"业务证据必须包含有效的脱敏正文（最多 {MAX_LENGTH} 字符），不能只提供链接或路径")
    return {"attempt": task["attempt"], "body": body, "source": "submitted"}


def from_runner(task: dict, output: dict, config) -> dict | None:
    if has_assigned_scenarios(task):
        try:
            return _partitioned_runner_result(task, output, config)
        except Exception:
            # A malformed report must not block deliver on an assigned task; the
            # missing-evidence gate diagnoses it and can retain a safe prior fact.
            return None
    body = _redacted_body(output.get("report"), config, task)
    if body is not None:
        return {"attempt": task["attempt"], "body": body, "source": "runner"}
    if task.get("require_business_evidence") is True or "report" in task["acceptance"]:
        raise GateError(
            f"缺少有效的本轮共享验收报告（最多 {MAX_LENGTH} 字符）。"
            "请在执行器 report 字段写明脱敏结论、证据与限制，不能只把报告留在目标仓库。"
        )
    return None
