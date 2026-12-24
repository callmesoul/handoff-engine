"""Compare reported scenario observations; keep a bounded fallback for old Markdown reports."""

from __future__ import annotations

import json
import math
import re
from urllib.parse import urlsplit


_SCENARIO_FENCE = re.compile(r"^ {0,3}```handoff-evidence[ \t]*$", re.M)
_FENCE = re.compile(r"^ {0,3}```([^\n]*)\n(.*?)^ {0,3}```[ \t]*(?:\n|$)", re.M | re.S)
_SHA = re.compile(r"[0-9a-f]{40}")


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate evidence key")
        result[key] = value
    return result


def _non_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _parse_json(text: str) -> dict | None:
    try:
        value = json.loads(text, object_pairs_hook=_unique_pairs, parse_constant=_non_json_constant)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _single_block(body: str) -> tuple[re.Match[str] | None, str | None]:
    """Return the sole evidence fence match, or a stable format diagnostic."""
    normal = body.replace("\r\n", "\n")
    blocks = [match for match in _FENCE.finditer(normal) if match[1].strip() == "handoff-evidence"]
    if len(blocks) != 1 or len(_SCENARIO_FENCE.findall(normal)) != 1:
        return None, "本轮需要一份完整的 handoff-evidence 场景证据块"
    return blocks[0], None


def parse_role_observations(
    body: str, scenarios: dict, observed_sha: str | None
) -> tuple[dict | None, str | None]:
    """Parse one role's sanitized report without judging its actual values.

    This is the write-side contract for role submissions: shape and version are
    strict, while missing and mismatching business values are preserved for the
    gate to diagnose later.
    """
    match, error = _single_block(body)
    if error:
        return None, error
    assert match is not None
    data = _parse_json(match[2])
    if data is None or set(data) != {"observed_sha", "scenarios"} or not isinstance(data["scenarios"], dict):
        return None, "handoff-evidence 格式错误：需要 observed_sha 和以场景 ID 为键的 scenarios 对象"
    sha = data["observed_sha"]
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        return None, "handoff-evidence 缺少有效的实测 observed_sha"
    if sha != observed_sha:
        return None, "证据的 observed_sha 与本次验收环境不一致，请在当前部署版本重新取证"
    actuals = data["scenarios"]
    if any(
        key not in scenarios
        or type(value) not in (str, int, float, bool, type(None))
        or (isinstance(value, float) and not math.isfinite(value))
        for key, value in actuals.items()
    ):
        return None, "handoff-evidence 含未约定的场景 ID，或实测值不是 JSON 标量"
    return dict(actuals), None


def replace_role_observations(body: str, observed_sha: str, actuals: dict) -> str | None:
    """Keep sanitized Markdown prose, refreshing its sole evidence block.

    A partial role correction must retain earlier valid observations. Rewriting
    only the parsed scenarios object keeps those values bound to the same
    already-sanitized report instead of accepting arbitrary replacement text.
    """
    normal = body.replace("\r\n", "\n")
    match, error = _single_block(normal)
    if error:
        return None
    assert match is not None
    payload = json.dumps(
        {"observed_sha": observed_sha, "scenarios": {key: actuals[key] for key in sorted(actuals)}},
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return normal[: match.start(2)] + payload + "\n" + normal[match.end(2) :]


def scenario_gap(body: str, scenarios: dict, observed_sha: str | None) -> str | None:
    body = body.replace("\r\n", "\n")
    blocks = [match[2] for match in _FENCE.finditer(body) if match[1].strip() == "handoff-evidence"]
    if len(blocks) != 1 or len(_SCENARIO_FENCE.findall(body)) != 1:
        return "本轮需要一份完整的 handoff-evidence 场景证据块"
    data = _parse_json(blocks[0])
    if data is None or set(data) != {"observed_sha", "scenarios"} or not isinstance(data["scenarios"], dict):
        return "handoff-evidence 格式错误：需要 observed_sha 和以场景 ID 为键的 scenarios 对象"
    sha = data["observed_sha"]
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        return "handoff-evidence 缺少有效的实测 observed_sha"
    if sha != observed_sha:
        return "证据的 observed_sha 与本次验收环境不一致，请在当前部署版本重新取证"
    actuals = data["scenarios"]
    if any(key not in scenarios or type(value) not in (str, int, float, bool, type(None))
           or (isinstance(value, float) and not math.isfinite(value))
           for key, value in actuals.items()):
        return "handoff-evidence 含未约定的场景 ID，或实测值不是 JSON 标量"
    missing, mismatched = [], []
    for key, spec in scenarios.items():
        if not spec.get("required", True):
            continue
        expected = spec["expected"]
        if key not in actuals:
            missing.append(key)
        elif type(actuals[key]) is not type(expected) or actuals[key] != expected:
            mismatched.append(key)
    gaps = []
    if missing:
        gaps.append("必验场景未提交实测值：" + "、".join(missing))
    if mismatched:
        gaps.append("必验场景实测值与预期不符：" + "、".join(mismatched))
    return "；".join(gaps) or None


# No contract IDs can be recovered reliably from older reports. Keep the positive
# signals narrow and do not read limitations or quoted historical reports as observations.
_HEADING = re.compile(r"^(#{1,6})\s+(.+)$")
_IGNORED_SECTION = re.compile(
    r"^(?:可选|未覆盖|未验证|上一轮|上轮|历史|预期|期望|本地测试|隔离测试|"
    r"optional\b|not covered\b|limitations?\b|previous\b|expected\b|local tests?\b)", re.I
)
_OPTIONAL_LINE = re.compile(r"^(?:[-*]\s*)?(?:可选|非必验|optional\b)", re.I)
_REQUIRED_LINE = re.compile(r"^(?:[-*]\s*)?(?:必验|必测|required\b|mandatory\b)", re.I)
_GAP = re.compile(
    r"未能?取[得到]|未取得|拿不到|未拿到|无法(?:走查|取得|访问|完成|核对|复现)"
    r"|走查不了|没有(?:取得|拿到)|未能完成|尚未执行|not\s+captured|unable\s+to\s+(?:access|verify)", re.I
)
_HTTP = re.compile(r"(?:\bHTTP|状态码|\bstatus code)\s*[:=：]?\s*([1-5]\d{2})\b", re.I)
_AUTH = re.compile(r"\bHTTP\s*[:=：]?\s*40[13]\b|返回\s*40[13]\b", re.I)
_EXPECTED = re.compile(r"(?:预期|期望|expected)\s*[:=：]?\s*(?:HTTP\s*)?([1-5]\d{2})\b", re.I)
_ACTUAL = re.compile(r"(?:实际(?:返回|状态(?:码)?)?|实测(?:返回|状态(?:码)?)?|observed|actual)"
                     r"\s*[:=：]?\s*(?:HTTP\s*)?([1-5]\d{2})\b", re.I)
_HTTP_REQUEST = re.compile(r"\b(?:GET|HEAD|POST|PUT|PATCH|DELETE)\s+(\S+).*?(?:→|->)\s*(?:HTTP|status code)\s+([1-5]\d{2})\b", re.I)
_VERSION = re.compile(r"(?:^|/)version/?$", re.I)
_VERSION_LINE = re.compile(r"/version(?=[/?#\s)）]|$)|(?:版本|version)\s*(?:接口|探测|检查|probe|check)", re.I)
_RESPONSE_OBJECT = re.compile(r"(?:实际|实测|actual|observed|real)\s*(?:响应|response)\s*[:：=]\s*(\{.*\})\s*$", re.I)
_ONLY_EXPECTED = re.compile(r"^(?:[-*]\s*)?(?:预期|期望|expect(?:ed)?)\b|^(?:[-*]\s*)?(?:预期|期望)\s*[：:]", re.I)
_BUSINESS_VALUE = re.compile(
    r"(?:\bstatus\s*[:=]\s*\"?(?:pending|paid|cancelled|refunded|active|inactive)\b"
    r"|\bcoverage(?:\.[a-z_]+)?\s*[:=]\s*\"?(?:PARTIAL|PAID|UNPAID)\b"
    r"|\b(?:remainingAmount|pricePerWeek|amount)\s*[:=]\s*\"?(?:\d+(?:\.\d+)?|null)\b"
    r"|\b(?:allowedActions|bankReceipts)\s*[:=]\s*\["
    r"|(?:时长|播放秒数|durationSeconds)\s*[:=：]\s*\"?\d+(?:\.\d+)?\"?[^\n]{0,20}(?:档|tier)"
    r"|(?:周价|一周总价|周总价|weekly\s*(?:price|total))\s*[:=：]\s*\"?(?:XCG\s*)?\d+(?:\.\d+)?"
    r"|(?:实际|实测|actual|observed)\s*[:=：]\s*\"?(?:\d+(?:\.\d+)?|null|true|false)\b)", re.I
)
_METADATA_KEYS = {"sha", "observed_sha", "commit", "commit_sha", "version", "build", "build_sha"}


def is_version_endpoint(url: str) -> bool:
    try:
        return bool(_VERSION.search(urlsplit(url.removeprefix("{base_url}")).path))
    except ValueError:
        return False


def _has_payload(data: object) -> bool:
    return isinstance(data, dict) and any(key.lower() not in _METADATA_KEYS for key in data)


def _legacy_fact_block(data: dict) -> bool:
    if _has_payload(data.get("detail")):
        return True
    endpoints = data.get("read_only_endpoints")
    if isinstance(endpoints, list):
        for item in endpoints:
            if not isinstance(item, dict):
                continue
            path = item.get("path")
            if (isinstance(path, str) and path.startswith("/") and not is_version_endpoint(path)
                    and _has_payload(item.get("data"))):
                return True
    checks = data.get("http_checks")
    if isinstance(checks, list):
        for check in checks:
            if not isinstance(check, dict) or check.get("status") != "passed":
                continue
            output = str(check.get("output") or "")
            request = _HTTP_REQUEST.search(output)
            expected = _EXPECTED.search(output)
            if request and not is_version_endpoint(request[1]) and (not expected or expected[1] == request[2]):
                return True
    return False


def _report_parts(body: str):
    start = 0
    for match in _FENCE.finditer(body):
        yield from body[start:match.start()].splitlines()
        yield match[1].strip(), match[2]
        start = match.end()
    yield from body[start:].splitlines()


def _legacy_blocks(body: str):
    """Yield business sections, excluding quotations, limitations and earlier reports."""
    skipped, limitations = 0, False
    lines: list[str] = []
    facts: list[dict] = []
    for part in _report_parts(body.replace("\r\n", "\n")):
        if isinstance(part, tuple):
            kind, text = part
            if not skipped and kind in ("json", "text", "") and (data := _parse_json(text)) is not None:
                facts.append(data)
            continue
        line = part.strip().replace("`", "").replace("**", "")
        heading = _HEADING.match(line)
        if heading:
            if lines or facts:
                yield lines, facts
                lines, facts = [], []
            level = len(heading[1])
            if skipped and level > skipped:
                continue
            skipped = level if _IGNORED_SECTION.match(heading[2]) else 0
            limitations = heading[2].startswith(("未覆盖", "未验证"))
        if skipped:
            if limitations and _REQUIRED_LINE.match(line) and _GAP.search(line):
                yield [line], []
            continue
        if not line.startswith(">") and not _OPTIONAL_LINE.match(line):
            lines.append(line)
    if lines or facts:
        yield lines, facts


def legacy_gap(body: str) -> str | None:
    observed = False
    for lines, facts in _legacy_blocks(body):
        text = "\n".join(lines)
        if _GAP.search(text):
            return "本轮报告自述未取得真实环境观测（例如接口 401、走查未完成）"
        candidates = [line for line in lines if not _VERSION_LINE.search(line)]
        expected_codes = [match[1] for line in candidates for match in _EXPECTED.finditer(line)]
        for line in candidates:
            explicit_expected = _EXPECTED.search(line)
            expected = explicit_expected[1] if explicit_expected else None
            expected_only = bool(_ONLY_EXPECTED.search(line))
            actual = _ACTUAL.search(line)
            request = _HTTP_REQUEST.search(line)
            code = actual[1] if actual else request[2] if request else None
            if code and expected is None and len(expected_codes) == 1:
                expected = expected_codes[0]
            if expected and code and expected != code:
                return "本轮报告记录的实际 HTTP 状态与预期不符"
            if _AUTH.search(line) and not expected_only and not (expected and code == expected):
                return "本轮报告缺少授权场景的实测证据：401/403 需同时注明预期与实际状态"
            response = _RESPONSE_OBJECT.search(line)
            observed |= bool(
                (expected and code == expected)
                or (not expected_only and (request or _BUSINESS_VALUE.search(line)
                    or (actual and _HTTP.search(line)) or (response and _has_payload(_parse_json(response[1])))))
            )
        observed |= any(_legacy_fact_block(data) for data in facts)
    return None if observed else "本轮报告缺少可核对的业务观测字段或实测结果（仅有部署 SHA / 版本检查不算）"
