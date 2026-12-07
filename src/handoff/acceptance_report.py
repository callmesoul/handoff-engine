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
