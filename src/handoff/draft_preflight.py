"""发单预检：拦住明显大任务、可脚本化场景误配人工证据门禁，以及非 /api 接口路径。

背景：dev-evidence-* 脚本已覆盖一批场景（见交接仓 config/checks.yaml 的映射
注释）。把这类场景写成 require_business_evidence + evidence_scenarios，会让
任务停在 deployed/awaiting_business_evidence，靠人写证据报告才能推进。本模块
在 create 写入 Git 之前就拒绝这种草稿，也拒绝同一断言的双重门禁。

**只收录脚本实际打印的 check 名**（tools/dev_evidence.py 里 check("...") 的
名字）。报告正文里给场景起的别名（例如 qa-fixture-rebuilt、portal-permission-
boundary）不是脚本 check 名，不能仅凭名字断言已被脚本覆盖，因此不在此表；
需要此类场景时，应让脚本输出同名 check，或在草稿里直接写脚本真实的 check 名。
"""

import re

from .errors import SchemaError

#: 这些脚本只属于该目标仓库；其它仓库的同名场景不适用。
REPO = "lunaXtech/dropspot-api"

#: 裸版本接口路径（不含 /api 前缀），例如 /v1/spotReview/detail。
BARE_API_PATH = re.compile(r"(?<![\w/])/v\d+(?:\.\d+)?/[A-Za-z0-9_.\-{}$%]+(?:/[A-Za-z0-9_.\-{}$%]+)*")

#: 明显大任务的保守阈值；命中后拦在 create 之前，避免只依赖代理记住 skill 提示词。
#: 这里只兜底「一眼超大」的草稿，不能替代发单前的语义判断与大任务拆分。
LARGE_TASK_CHARS = 12000
LARGE_TASK_HEADING_CHARS = 8000
LARGE_TASK_HEADINGS = 8
LARGE_TASK_SCENARIOS = 8

# 场景 ID（= 脚本 check 名）→ 已登记的 repo_script 名称。
# 必须与交接仓 config/checks.yaml 的覆盖注释保持一致。
COVERED: dict[str, str] = {
    # dev-evidence-host-payout（--suite host-payout）
    "fixture-slot-selected": "dev-evidence-host-payout",
    "fixture-seed-consistent": "dev-evidence-host-payout",
    "small-payable": "dev-evidence-host-payout",
    "outstanding-no-confirm-evidence": "dev-evidence-host-payout",
    "fixture-untransferred": "dev-evidence-host-payout",
    "db-consistency-invariant": "dev-evidence-host-payout",
    "paid-real-confirmations-preserved": "dev-evidence-host-payout",
    "missing-bank-details": "dev-evidence-host-payout",
    "manual-confirm-idempotent": "dev-evidence-host-payout",
    "manual-confirm-conflict": "dev-evidence-host-payout",
    "boundary-unauth-401": "dev-evidence-host-payout",
    "boundary-badsession-401": "dev-evidence-host-payout",
    "boundary-nobilling-403": "dev-evidence-host-payout",
    "boundary-invalid-period-400": "dev-evidence-host-payout",
    "boundary-invalid-status-400": "dev-evidence-host-payout",
    "boundary-unknown-id-404": "dev-evidence-host-payout",
    "boundary-future-time-400": "dev-evidence-host-payout",
    # dev-evidence-notification-inbox（--suite notification-inbox）
    "seed-deliver-inbox": "dev-evidence-notification-inbox",
    "sse-targeted": "dev-evidence-notification-inbox",
    "sse-refresh": "dev-evidence-notification-inbox",
    "unread-count": "dev-evidence-notification-inbox",
    "list-filters": "dev-evidence-notification-inbox",
    "list-unread-filter": "dev-evidence-notification-inbox",
    "mark-single": "dev-evidence-notification-inbox",
    "mark-single-idempotent": "dev-evidence-notification-inbox",
    "mark-all": "dev-evidence-notification-inbox",
    "account-isolation": "dev-evidence-notification-inbox",
}


def _already_blocking(checks: list, script: str) -> bool:
    """acceptance.checks 里是否已有引用该脚本的 blocking 检查。"""
    for item in checks or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") != "repo_script" or item.get("name") != script:
            continue
        if item.get("severity") == "blocking":
            return True
    return False


def _api_path_errors(draft: dict) -> list[str]:
    """dropspot-api 契约路径必须 /api 开头；拒绝在草稿中要求新增裸 /v1/... 接口。"""
    errors: list[str] = []

    def scan(value, field: str) -> None:
        if isinstance(value, str):
            for hit in dict.fromkeys(BARE_API_PATH.findall(value)):
                errors.append(
                    f"{field} 含非 /api 开头的接口路径 {hit!r}："
                    f"请改为 /api{hit}；禁止发单要求后端新增裸 /v1/... 接口。"
                )
        elif isinstance(value, list):
            for i, item in enumerate(value):
                scan(item, f"{field}[{i}]")
        elif isinstance(value, dict):
            for k, v in value.items():
                if k == "old":
                    continue  # requirement_replacements.old 引用待修正的历史错误路径
                scan(v, f"{field}.{k}")

    scan(draft.get("requirement"), "requirement")
    scan(draft.get("acceptance"), "acceptance")
    for i, item in enumerate(draft.get("requirement_replacements") or []):
        if isinstance(item, dict) and "new" in item:
            scan(item["new"], f"requirement_replacements[{i}].new")
    return errors


def _large_task_size(draft: dict) -> str | None:
    requirement = draft.get("requirement")
    text = requirement if isinstance(requirement, str) else ""
    heading_count = sum(
        1 for line in text.splitlines() if line.startswith("## ")
    )
    acceptance = draft.get("acceptance")
    scenarios = acceptance.get("evidence_scenarios") if isinstance(acceptance, dict) else None
    scenario_count = len(scenarios) if isinstance(scenarios, dict) else 0
    if not (
        scenario_count >= LARGE_TASK_SCENARIOS
        or len(text) >= LARGE_TASK_CHARS
        or (len(text) >= LARGE_TASK_HEADING_CHARS and heading_count >= LARGE_TASK_HEADINGS)
    ):
        return None
    return f"{len(text)} 字、{heading_count} 个二级章节、{scenario_count} 个业务证据场景"


def _split_reason(draft: dict) -> str | None:
    value = draft.get("split_exception")
    if not isinstance(value, str):
        return None
    value = value.strip()
    if len(value) > 500 or sum(ch.isalnum() for ch in value) < 12:
        return None
    return value


def _large_task_errors(draft: dict, *, confirmed: bool | None) -> list[str]:
    size = _large_task_size(draft)
    if size is None or (_split_reason(draft) and (confirmed is None or confirmed is True)):
        return []
    return [
        f"疑似大任务（requirement {size}）："
        "发单前必须按 handoff skill「大任务拆分与会话分配」判断并拆成多个可独立验收的小任务，"
        "按依赖分别 preflight + create。确属原子任务时，须说明不可拆的具体理由（`split_exception`，"
        "至少 12 个文字或数字、最多 500 字符），并在建单时明确确认（CLI: --confirm-split-exception，"
        "面板：勾选不可拆确认）；不要删验收场景来绕过此检查。"
    ]


def preflight(draft: dict, *, split_exception_confirmed: bool | None = None) -> list[str]:
    """检查草稿；None 仅预览理由，不代表建单已确认。"""
    errors: list[str] = []
    if not isinstance(draft, dict):
        return ["草稿顶层必须是 JSON 对象"]

    errors.extend(_large_task_errors(draft, confirmed=split_exception_confirmed))

    # 覆盖表只对 lunaXtech/dropspot-api 有效，别误伤其它仓库的同名场景。
    target_repo = ((draft.get("target") or {}).get("repo") or "").strip()
    if target_repo and target_repo != REPO:
        return errors

    errors.extend(_api_path_errors(draft))

    acceptance = draft.get("acceptance") or {}
    checks = acceptance.get("checks") or []
    scenarios = acceptance.get("evidence_scenarios") or {}
    require = draft.get("require_business_evidence") is True

    if not isinstance(scenarios, dict):
        return ["acceptance.evidence_scenarios 必须是对象"]

    hits = {sid: script for sid, script in COVERED.items() if sid in scenarios}
    if not hits:
        return errors

    if not require:
        for sid, script in sorted(hits.items()):
            if not _already_blocking(checks, script):
                errors.append(
                    f"场景 {sid!r} 已由 {script!r} 覆盖，但 acceptance.checks 里"
                    f"没有对应的 blocking repo_script 检查；请补上，不要只写在正文里。"
                )
        return errors

    for sid, script in sorted(hits.items()):
        if _already_blocking(checks, script):
            errors.append(
                f"场景 {sid!r} 同时配成 blocking 检查和业务证据门禁（同一断言不能双门禁）："
                f"请删掉 acceptance.evidence_scenarios 里的该场景，"
                f"并关闭顶层 require_business_evidence（若没有其它未覆盖场景）。"
            )
        else:
            errors.append(
                f"场景 {sid!r} 已由已登记脚本 {script!r} 覆盖，不应写成人工业务证据："
                f"把它从 evidence_scenarios 移到 acceptance.checks 的 "
                f"repo_script blocking 检查（type=repo_script, "
                f"repo={REPO}, name={script!r}, "
                f"severity='blocking'），并关闭顶层 require_business_evidence。"
            )
    return errors


def validate_create(draft: dict, *, split_exception_confirmed: bool) -> str | None:
    """两个建单入口共用；返回确实用到的豁免理由以供审计。"""
    errors = preflight(draft, split_exception_confirmed=split_exception_confirmed is True)
    if errors:
        raise SchemaError("发单预检未通过（详见 errors）", errors=errors)
    return _split_reason(draft) if _large_task_size(draft) is not None else None
