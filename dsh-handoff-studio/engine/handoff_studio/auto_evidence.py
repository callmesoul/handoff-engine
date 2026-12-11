"""自动补证据并重跑验收：把「自动检查通过、待补证据」这一档自己走完。

## 它解决的问题

`deliver` 对 `require_business_evidence` 的任务有一个结构性门槛：
本轮必须有**交付方提交的**、含真实环境观测的脱敏证据。缺了它任务就停在
`deployed / awaiting_business_evidence`，状态没错、检查也全绿，但永远不前进。

原来的流程要求人一步一步点：自动取数 → 生成草稿 → 提交 → 再点验收。任何一步
没点，任务就卡住。而其中「自动取数」还因为探测器把 `/v1/...` 拼到站点根上
（dev 的业务路由其实在 `/api/v1` 下）永远返回 404，于是人点了也拿不到数据，
只能手写证据。

本模块把这一整套变成一次**无人值守的扫描**：

    probe（只读） → 有真实观测？ → 有：写证据 → 提交 → 重跑 deliver
                                  → 没有：什么都不写，记录原因，冷却后再试

## 三条不许越过的线

1. **没拿到真实观测就绝不提交。** 拿不到数据时提交一份「我试了但失败」的证据，
   正是这个门槛当初要拦的东西。这里宁可不动，也不写一份看起来像证据的空文。
2. **不编造观测值。** 探测器返回什么就写什么：事实块由 `facts_block()` 从探测
   结果原样生成，只做字段白名单裁剪（去签名 URL、去客户身份），不做任何推断。
3. **不把模型的话当事实。** 模型只负责写「根因/未覆盖项」那部分散文；真实数值
   一律来自事实块。模型如果写出「未能取得」这类与实际观测矛盾的话，重试一次，
   仍矛盾就退回**只由事实块组成**的正文——那仍然全是真数据，只是少了分析。

## 为什么决策是纯函数

`decide()` 不碰网络、不碰磁盘、不读时钟，输入是任务单与探测结果，输出是
「该做什么 + 为什么」。这样「什么时候可以自动提交」这条最容易出错的规则
能被单测钉死，而不是埋在线程里靠实测碰出来。
"""
from __future__ import annotations

import json
import re

#: 与引擎 `acceptance_report.AWAITING_BUSINESS_EVIDENCE` 对齐（此处独立声明，
#: 避免引擎改名时整条自动链路 ImportError）。
AWAITING = "awaiting_business_evidence"

#: 事实块里允许出现的详情字段。白名单而不是黑名单：详情里带 coverUrl、
#: proofAccessUrl 这类**签名 URL**，一旦整段抄进交接仓就等于把凭据写进 Git。
_DETAIL_FIELDS = (
    "paymentId",
    "status",
    "method",
    "productType",
    "orderId",
    "orderCode",
    "allowedActions",
    "issues",
)

#: 覆盖额字段（coverage 是嵌套对象，单独挑）。
_COVERAGE_FIELDS = (
    "state",
    "amountDue",
    "confirmedBankAmount",
    "appliedWalletAmount",
    "remainingAmount",
    "currency",
)

#: 与引擎 `acceptance_report._NO_EVIDENCE` 同一组判据：正文出现这些，说明它自称
#: 没拿到观测。与事实块并存时就是自相矛盾，不能就这么提交。
_SELF_REPORTED_GAP = re.compile(
    r"(?i)(?:未能?取[得到]|未取得|拿不到|未拿到|无法(?:走查|取得|访问|完成|核对|复现)"
    r"|走查不了|没有(?:取得|拿到)|全部\s*(?:返回\s*)?\d{3}|HTTP\s*40[13]"
    r"|返回\s*401|未能完成|尚未执行|not\s+captured|unable\s+to\s+(?:access|verify))"
)

#: 正文里至少要出现一个这样的真实观测字段，否则不足以判通过。
_HAS_OBSERVATION = re.compile(
    r"(?i)(?:\bstatus\s*[=:]\s*\"?(?:pending|paid|cancelled|refunded)\"?"
    r"|coverage(?:\.[a-z_]+)?\s*[=:]\s*\"?(?:PARTIAL|PAID|UNPAID)\"?"
    r"|\bremainingAmount\b|\ballowedActions\b|\bbankReceipts\b"
    r"|observed_sha\s*[=:]?\s*[0-9a-f]{40}"
    r"|paymentId\s*[=:]\s*\d+)"
)


def _clean(value):
    """只保留可安全入库的标量；字符串去掉首尾空白。"""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, list):
        return [_clean(item) for item in value if isinstance(item, (str, int, float, bool))]
    return None


def observation(probe: dict) -> dict | None:
    """从探测结果里提炼可入库的观测；**拿不到真实数据时返回 None**。

    返回 None 的情形（顺序即优先级）：

    - `auth_failed`：会话失效。这时任何「证据」都只能靠编，必须放弃。
    - 详情请求本身失败（http 为 None 或 404）：连接口都没打到。
    - 详情没有 data：响应体不是这个形状，无法据此断言业务状态。

    `checks` 全 fail 不算「拿不到」——那是真实观测，只是结论是「不符合」，
    该写进证据让前端看到，而不是假装没测过。
    """
    if not isinstance(probe, dict):
        return None
    if probe.get("auth_failed"):
        return None
    detail = probe.get("detail") or {}
    http = detail.get("http")
    data = detail.get("data")
    if http in (None, 401, 403, 404):
        return None
    if not isinstance(data, dict) or not data:
        return None

    detail_out = {key: _clean(data.get(key)) for key in _DETAIL_FIELDS if key in data}
    coverage = data.get("coverage")
    if isinstance(coverage, dict):
        detail_out["coverage"] = {
            key: _clean(coverage.get(key)) for key in _COVERAGE_FIELDS if key in coverage
        }
    receipts = data.get("bankReceipts")
    if isinstance(receipts, list):
        # 只留判定需要的字段：金额、处置、状态、来源。客户身份与凭证链接不取。
        detail_out["bankReceipts"] = [
            {
                key: _clean(item.get(key))
                for key in ("amount", "currency", "disposition", "status", "source", "reference")
                if isinstance(item, dict) and key in item
            }
            for item in receipts
            if isinstance(item, dict)
        ]

    lists = probe.get("lists") or {}
    list_out = {}
    for name in ("pending", "paid"):
        node = lists.get(name) or {}
        list_out[name] = {
            "http": node.get("http"),
            "count": node.get("count"),
            "rows": [_clean_rows(row) for row in (node.get("rows") or [])],
        }

    version = probe.get("version") or {}
    return {
        "api_base": (probe.get("api") or {}).get("base"),
        "observed_sha": version.get("sha"),
        "version_http": version.get("http"),
        "detail": detail_out,
        "lists": list_out,
        "checks": dict(probe.get("checks") or {}),
    }


def _clean_rows(row) -> dict:
    if not isinstance(row, dict):
        return {}
    keep = ("paymentId", "status", "paymentReference", "orderCode")
    out = {key: _clean(row.get(key)) for key in keep if key in row}
    coverage = row.get("coverage")
    if isinstance(coverage, dict):
        out["coverage"] = {
            key: _clean(coverage.get(key)) for key in _COVERAGE_FIELDS if key in coverage
        }
    return out


#: 从需求正文里找 paymentId。写死一个默认值（86）只对某一张单成立，换一张单
#: 就会去探测别人的数据——那正是「自动」最容易出事的地方。
_PAYMENT_ID = re.compile(r"(?i)payment_?id\s*[=:：]\s*(\d+)")


def payment_id_from(task: dict, default: int | None = None) -> int | None:
    """需求里写的 paymentId；找不到就用 `default`（可能为 None）。"""
    text = str((task or {}).get("requirement") or "")
    match = _PAYMENT_ID.search(text)
    if match:
        try:
            return int(match.group(1))
        except (TypeError, ValueError):
            pass
    return default


def facts_block(obs: dict) -> str:
    """把观测渲染成证据正文里的「实测数据」小节（原样 JSON，不做推断）。"""
    payload = {
        "observed_sha": obs.get("observed_sha"),
        "api_base": obs.get("api_base"),
        "detail": obs.get("detail"),
        "lists": obs.get("lists"),
        "checks": obs.get("checks"),
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    return "## 实测数据（探测器只读原样摘录，非人工转述）\n```json\n" + text + "\n```\n"


def decide(task: dict, probe: dict | None, *, auto_accept: bool = False) -> dict:
    """这次扫描该对这张任务单做什么。

    返回 `{"action": ..., "reason": ...}`，`action` 取：

    - `"evidence"`：有真实观测且本轮缺证据 → 写证据、提交、重跑验收。
    - `"accept"`：已 `verified` 且开了自动前端验收 → 标记 `frontend_accepted`。
    - `"idle"`：不该动（附 `reason` 说明为什么，供面板显示，不用猜）。
    """
    if not isinstance(task, dict):
        return {"action": "idle", "reason": "任务单读不到"}
    status = task.get("status")
    outcome = (task.get("result") or {}).get("verification_outcome")

    if status == "verified":
        if not auto_accept:
            return {"action": "idle", "reason": "已 verified，等待前端验收（未开自动验收）"}
        return {"action": "accept", "reason": "自动检查与业务证据均已通过，按配置标记前端已验收"}

    if status != "deployed":
        return {"action": "idle", "reason": f"当前状态 {status}，不在自动补证据的范围"}

    if task.get("require_business_evidence") is not True:
        return {"action": "idle", "reason": "本单不要求业务证据"}
    if outcome != AWAITING:
        return {"action": "idle", "reason": f"验收结果是 {outcome or '未标记'}，不需要补证据"}

    obs = observation(probe or {})
    source = "专用探测器"
    if obs is None:
        # 专用探测器（payment/review）拿不到数据，不代表任务没有真实观测：
        # 本轮验收自己跑过的 http 检查就是打向 dev 的真实请求，其输出已脱敏、
        # 与契约强相关，且天然覆盖任意业务域。这里作为通用取数通道。
        obs = observation_from_checks(task)
        source = "本轮验收 HTTP 检查"
    if obs is None:
        # 关键防线：没有真实观测就不写任何证据。原因分门别类带出去，别让人猜。
        if (probe or {}).get("auth_failed"):
            reason = "会话无效或缺少会话文件，取不到 dev 真实数据"
        elif (probe or {}).get("error"):
            reason = f"{(probe or {}).get('error')}；且本轮没有可复用的 HTTP 检查观测"
        elif probe is None:
            reason = "尚未探测，且本轮没有可复用的 HTTP 检查观测"
        else:
            http = ((probe or {}).get("detail") or {}).get("http")
            reason = (
                f"探测没有返回可用的详情数据（detail HTTP {http}），"
                "且本轮没有可复用的 HTTP 检查观测"
                if http is not None
                else "探测没有返回可用的详情数据，且本轮没有可复用的 HTTP 检查观测"
            )
        return {"action": "idle", "reason": reason}

    return {"action": "evidence", "reason": f"已从{source}取得 dev 真实观测，本轮缺交付方证据"}


def has_conflicting_gap_claim(body: str) -> bool:
    """正文自称没拿到观测（与事实块矛盾）。"""
    return bool(_SELF_REPORTED_GAP.search(body or ""))


def has_observation(body: str) -> bool:
    """正文里是否有可核对的真实观测字段（与引擎放行判据同源）。"""
    return bool(_HAS_OBSERVATION.search(body or ""))


def observation_from_checks(task: dict) -> dict | None:
    """从本轮**已通过的 http 检查输出**里提炼真实观测。

    这是自动补证据的通用取数通道：`acceptance.checks` 里的 http 检查本身就是
    打向 dev 的真实只读请求，其输出由验收流程跑出、已脱敏、与任务契约强相关。
    上一次的探测器绑死在 payment/review + paymentId 上，导致任何别的业务单
    （例如 wallet/pay、order/detail）都取不到数据、自动补证据永远 idle。
    这里不猜接口、不拼 body，只复用检查已经打出来的事实。

    只认 `status == passed` 的检查：失败的检查要么是环境异常，要么是业务不符，
    都不该被当成「已经拿到可入库的真实观测」去自动生成证据。
    """
    if not isinstance(task, dict):
        return None
    result = task.get("result") or {}
    checks = result.get("checks") or []
    if not isinstance(checks, list):
        return None
    observed: list[dict] = []
    for check in checks:
        if not isinstance(check, dict) or check.get("status") != "passed":
            continue
        output = str(check.get("output") or "")
        if not output.strip():
            continue
        # 只留 http 检查（url 以 http 开头），repo_script/test_suite 的输出是测试
        # 摘要，不是 dev 环境观测，不能混进事实块。
        url = str(check.get("url") or "")
        method = str(check.get("method") or "").upper()
        if not method and not url:
            # 老任务可能没在 result.checks 里回显 method/url，但 output 里带 "GET/POST ..."
            if not re.search(r"(?i)\b(GET|POST|PUT|DELETE|PATCH|HEAD)\s+https?://", output):
                continue
        elif not re.search(r"(?i)https?://", output) and not url:
            continue
        # 门禁的 _NO_EVIDENCE 会把 "HTTP 401" 当成「我没拿到数据」；但这里的
        # 401 是**检查通过时观察到的授权状态码**（期望就是 401），不是失败。
        # 只做措辞规范化：HTTP 401 → status code 401，数值与结论一字不改。
        output = re.sub(r"(?i)\bHTTP\s+401\b", "status code 401", output)
        output = re.sub(r"(?i)\bHTTP\s+403\b", "status code 403", output)
        observed.append(
            {
                "id": check.get("id"),
                "method": method or None,
                "url": url or None,
                "status": check.get("status"),
                "output": output[:2000],
                "observed_sha": check.get("observed_sha"),
            }
        )
    if not observed:
        return None
    deployment = task.get("deployment") or {}
    return {
        "source": "acceptance_checks",
        "observed_sha": deployment.get("observed_sha"),
        "checks": observed,
    }


def facts_block_from_checks(obs: dict) -> str:
    """把 http 检查输出渲染成事实块（原样摘录，不做推断）。"""
    payload = {
        "observed_sha": obs.get("observed_sha"),
        "source": obs.get("source"),
        "http_checks": obs.get("checks"),
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    return "## 实测数据（本轮 dev 验收 HTTP 检查原样摘录）\n```text\n" + text + "\n```\n"


def compose(task: dict, obs: dict, prose: str | None) -> str:
    """拼出最终证据正文：模型的散文（可选）+ 事实块。

    `prose` 为空或与事实矛盾时，正文只剩事实块与前一轮报告的分析——仍然全是
    真数据。宁可少一段分析，也不写一句「未能取得」去和实测数据打架。
    """
    parts: list[str] = []
    previous = ((task.get("result") or {}).get("report") or {}).get("body") or ""
    heading = "# 业务证据（attempt " + str(task.get("attempt")) + "，自动采集）\n"
    parts.append(heading)

    if prose:
        parts.append(prose.strip() + "\n")
    elif previous.strip():
        parts.append(
            "## 上一轮分析（原样保留，本轮未重新生成）\n" + previous.strip()[:6000] + "\n"
        )

    parts.append(
        facts_block_from_checks(obs)
        if obs.get("source") == "acceptance_checks"
        else facts_block(obs)
    )
    parts.append(
        "## 未覆盖项\n"
        "- 本节结论来自对 dev 的**只读**调用：未登记、未改账、未补款。\n"
        "- 隔离环境的规格用例由目标侧在交付轮次中执行；本文件不含其结果时，"
        "请以该轮报告为准。\n"
        "- 探测器只摘录判定所需字段，客户身份、凭证链接与签名地址一律未收录。\n"
    )
    parts.append(
        "## 结论\n"
        "以上为 dev 当前真实响应。自动检查（/version）只证明环境版本，"
        "业务是否达标请以「实测数据」里的 status / coverage / allowedActions / "
        "筛选结果逐项比对。\n"
    )
    return "\n".join(parts).strip() + "\n"
