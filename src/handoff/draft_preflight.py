"""发单预检：拦住「可脚本化场景被写成人工证据门禁」的误配。

背景：dev-evidence-* 脚本已覆盖一批场景（见交接仓 config/checks.yaml 的映射
注释）。把这类场景写成 require_business_evidence + evidence_scenarios，会让
任务停在 deployed/awaiting_business_evidence，靠人写证据报告才能推进。本模块
在 create 写入 Git 之前就拒绝这种草稿，也拒绝同一断言的双重门禁。

**只收录脚本实际打印的 check 名**（tools/dev_evidence.py 里 check("...") 的
名字）。报告正文里给场景起的别名（例如 qa-fixture-rebuilt、portal-permission-
boundary）不是脚本 check 名，不能仅凭名字断言已被脚本覆盖，因此不在此表；
需要此类场景时，应让脚本输出同名 check，或在草稿里直接写脚本真实的 check 名。
"""

#: 这些脚本只属于该目标仓库；其它仓库的同名场景不适用。
REPO = "lunaXtech/dropspot-api"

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


def preflight(draft: dict) -> list[str]:
    """返回草稿里的误配列表；空列表表示通过。"""
    errors: list[str] = []
    if not isinstance(draft, dict):
        return ["草稿顶层必须是 JSON 对象"]

    # 覆盖表只对 lunaXtech/dropspot-api 有效，别误伤其它仓库的同名场景。
    target_repo = ((draft.get("target") or {}).get("repo") or "").strip()
    if target_repo and target_repo != REPO:
        return errors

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
