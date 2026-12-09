"""Shared, attempt-scoped acceptance reports; never read another repository here."""

from __future__ import annotations

import re

from .errors import GateError, SchemaError
from .sanitize import redact
from .secrets import redact_task_secrets

DEFAULT_INSTRUCTIONS = (
    "说明本次交付的结论、支撑证据（含适用的时间或版本）及未验证项；"
    "逐条回答需求中要求前端核实的问题。只提供可在交接仓共享的脱敏内容。"
)
MAX_LENGTH = 12_000
REQUIRED_STATES = frozenset({
    "delivered", "awaiting_merge", "merged", "deployed", "verifying", "verified", "frontend_accepted",
})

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


def current_report(task: dict) -> dict | None:
    report = (task.get("result") or {}).get("report")
    if not isinstance(report, dict) or report.get("attempt") != task.get("attempt"):
        return None
    body = report.get("body")
    return report if isinstance(body, str) and len(body) <= MAX_LENGTH and _has_body(body) else None


#: 验收流程自动生成的报告在首行带这个标记；这类报告不是后端证据，每次验收都应
#: 按最新观察刷新，否则会留下「报告说旧 SHA、任务单说新 SHA」的自相矛盾。
AUTO_MARKER = "验收流程自动生成"

_SHA40 = re.compile(r"\b[0-9a-f]{40}\b")


def is_auto_generated(report: dict | None) -> bool:
    """这份报告是不是验收流程自动生成的（而非后端提交的）。"""
    if not isinstance(report, dict):
        return False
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
    前端核对。目标/基线 SHA 通常也出现在报告里，所以不能用「有交集」来判新——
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
    """当前 attempt 的报告是否该由验收流程重写。

    - 没有有效报告：要生成；
    - 报告是自动生成的：要按本次验收的最新观察刷新（它是引擎产物，不是后端证据）；
    - 报告与当前验收事实矛盾（陈旧）：要刷新，否则会拿旧 SHA 误导核对；
    - 其余（后端提交且仍与当前事实一致）：不覆盖，尊重执行器的原始交付。
    """
    report = current_report(task)
    if report is None:
        return True
    return is_auto_generated(report) or is_stale(task, report)


def missing_report(task: dict) -> bool:
    return "report" in (task.get("acceptance") or {}) and current_report(task) is None


def from_runner(task: dict, output: dict, config) -> dict | None:
    raw = output.get("report")
    if isinstance(raw, str) and len(raw) <= MAX_LENGTH:
        body = redact_task_secrets(raw, config, task, include_agent_secrets=True)
        body = _SENSITIVE_HEADER.sub("[redacted sensitive header]", body)
        body = _URL_SUFFIX.sub(r"\1", body)
        body = redact(body).strip()
        if len(body) <= MAX_LENGTH and _has_body(body):
            return {"attempt": task["attempt"], "body": body}
    if "report" in task["acceptance"]:
        raise GateError(
            f"缺少有效的本轮共享验收报告（最多 {MAX_LENGTH} 字符）。"
            "请在执行器 report 字段写明脱敏结论、证据与限制，不能只把报告留在目标仓库。"
        )
    return None
