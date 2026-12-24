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
3. **不把模型的话当事实。** 模型和旧报告只作为引用的补充分析；验收只读取当前取证的事实块。

## 为什么决策是纯函数

`decide()` 不碰网络、不碰磁盘、不读时钟，输入是任务单与探测结果，输出是
「该做什么 + 为什么」。这样「什么时候可以自动提交」这条最容易出错的规则
能被单测钉死，而不是埋在线程里靠实测碰出来。
"""
from __future__ import annotations

import json
import re

from handoff.acceptance_report import AUTO_MARKER, has_environment_evidence, missing_evidence_reason
from handoff.evidence import is_version_endpoint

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
        if gap := missing_evidence_reason(task):
            return {"action": "idle", "reason": "已验收快照需要重验：" + gap}
        return {"action": "accept", "reason": "自动检查与业务证据均已通过，按配置标记前端已验收"}

    if status != "deployed":
        return {"action": "idle", "reason": f"当前状态 {status}，不在自动补证据的范围"}

    if task.get("require_business_evidence") is not True:
        return {"action": "idle", "reason": "本单不要求业务证据"}
    if outcome != AWAITING:
        return {"action": "idle", "reason": f"验收结果是 {outcome or '未标记'}，不需要补证据"}

    if (task.get("acceptance") or {}).get("evidence_scenarios"):
        return {"action": "idle", "reason": "需由执行方按约定场景提交实际值；通用探测不能代替场景实测"}

    obs = observation(probe or {})
    source = "专用探测器"
    if obs is None:
        # 需求驱动探测：从 requirement 里显式声明的只读接口取数。这是覆盖
        # 「acceptance.checks 只有 version」那类任务的唯一通道。
        obs = observation_from_endpoints(probe)
        source = "需求声明的只读接口"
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


#: 需求里显式写出的接口：`POST /api/v1/payment/review/orders/list`。
#: 只认相对路径（以 / 开头），避免需求里提到的外部 URL 被当成探测目标。
_API_MENTION = re.compile(r"(?i)\b(GET|POST)\s+(/[A-Za-z0-9_\-./{}]+)")
#: 写语义路径命中就绝不自动调用——自动补证据只能读，不能改任何状态。
_WRITE_HINT = re.compile(
    r"(?i)(apply|reject|create|update|delete|remove|cancel|refund|confirm|approve"
    r"|submit|modify|edit|upload|bind|unbind|/pay\b|/pay$|/close|/set\b)"
)
#: 只读语义路径，必须命中其一才进入候选。
_READ_HINT = re.compile(r"(?i)(list|detail|get\b|query|info|status|summary|review|search|find|view)")

#: 响应脱敏时整字段丢掉的键（含身份、凭据、签名地址）。
_SENSITIVE_KEY = re.compile(
    r"(?i)(url|uri|href|signature|credential|token|cookie|secret|password"
    r"|email|phone|avatar|address|firstName|lastName|name\b|company)"
)


def interfaces_from_requirement(task: dict) -> list[dict]:
    """从需求里提取**显式声明的只读接口**，供自动探测器调用。

    这是自动补证据的最后一块拼图：有些任务的 `acceptance.checks` 只有 `/version`，
    而 /version 明确不算业务证据；业务只读接口只写在 requirement 里。没有这条通道，
    自动线程永远拿不到这类任务的观测，只能等人手工补证据。

    安全约束（缺一不可，改动前请逐条核对）：

    - 只认**相对路径**（`/(api|v1)/...`），绝不从需求文本里取外部 URL；
    - 路径命中 `_WRITE_HINT`（apply/reject/pay/cancel/...）直接丢弃——自动探测只读；
    - 路径必须命中 `_READ_HINT`（list/detail/query/...）才保留；
    - 最多返回 6 个接口，避免一份长需求打出几十个请求；
    - 同一 (method, path) 去重。

    返回的接口只有 method/path；body 由 `readonly_body()` 按路径语义生成，
    不带任何来自需求正文的原始参数值，防止把示例里的客户数据发出去。
    """
    if not isinstance(task, dict):
        return []
    text = str(task.get("requirement") or "")
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for match in _API_MENTION.finditer(text):
        method, path = match.group(1).upper(), match.group(2)
        # 剥掉结尾的参数占位符：/orders/detail{rowKey} → /orders/detail
        path = path.split("{", 1)[0].rstrip("/")
        if not (path.startswith("/api/") or path.startswith("/v1/")):
            continue
        if _WRITE_HINT.search(path) or not _READ_HINT.search(path):
            continue
        key = (method, path)
        if key in seen:
            continue
        seen.add(key)
        out.append({"method": method, "path": path})
        if len(out) >= 6:
            break
    return out


def readonly_body(path: str) -> dict | None:
    """只读接口的通用探测 body。

    - `...list` → 最小分页参数（pageSize=1，只看结构，不拉全量数据）；
    - GET 与其它 → 无 body。

    **绝不**从需求正文复制参数值：示例里的 keyword / rowKey 可能是真实客户数据。
    """
    if re.search(r"(?i)(list|search|find|query)\b", path):
        return {"page": 1, "pageSize": 1}
    return None


def _safe_response(value, *, depth: int = 0, max_depth: int = 6):
    """递归裁剪响应：丢掉身份/凭据/签名地址字段，限制深度与条数。"""
    if depth > max_depth:
        return None
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if _SENSITIVE_KEY.search(str(key)):
                continue
            cleaned = _safe_response(item, depth=depth + 1, max_depth=max_depth)
            if cleaned is not None:
                out[str(key)[:60]] = cleaned
        return out
    if isinstance(value, list):
        return [
            cleaned
            for item in value[:20]
            if (cleaned := _safe_response(item, depth=depth + 1, max_depth=max_depth)) is not None
        ]
    if isinstance(value, str):
        return value[:500]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return None


def observation_from_endpoints(probe: dict | None) -> dict | None:
    """从需求驱动探测结果提炼可入库观测。"""
    if not isinstance(probe, dict) or probe.get("source") != "requirement_probe":
        return None
    endpoints = probe.get("endpoints") or []
    good: list[dict] = []
    for endpoint in endpoints:
        if not isinstance(endpoint, dict) or endpoint.get("http") != 200:
            continue
        if is_version_endpoint(str(endpoint.get("path") or "")):
            continue
        data = endpoint.get("data")
        if not isinstance(data, dict) or not data:
            continue
        cleaned = _safe_response(data)
        if not cleaned:
            continue
        good.append(
            {
                "method": endpoint.get("method"),
                "path": endpoint.get("path"),
                "data": cleaned,
            }
        )
    if not good:
        return None
    return {
        "source": "requirement_probe",
        "observed_sha": probe.get("observed_sha"),
        "endpoints": good,
    }


def facts_block_from_endpoints(obs: dict) -> str:
    """需求驱动探测的事实块（只读响应，已脱敏）。"""
    payload = {
        "observed_sha": obs.get("observed_sha"),
        "source": obs.get("source"),
        "read_only_endpoints": obs.get("endpoints"),
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    return "## 实测数据（需求声明的只读接口响应，已脱敏）\n```json\n" + text + "\n```\n"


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
    specs = {item["id"]: item for item in (task.get("acceptance") or {}).get("checks", [])}
    deployment = task.get("deployment") or {}
    observed: list[dict] = []
    for check in checks:
        if not isinstance(check, dict) or check.get("status") != "passed":
            continue
        output = str(check.get("output") or "")
        if not output.strip():
            continue
        spec = specs.get(check.get("id"), check)
        if spec.get("type") not in (None, "http"):
            continue
        request = re.match(r"(GET|POST|PUT|DELETE|PATCH|HEAD)\s+(https?://\S+)\s+→\s+HTTP\s+[1-5]\d{2}\b", output)
        if not request or is_version_endpoint(request[2]):
            continue
        url = str(spec.get("url") or request[2])
        if is_version_endpoint(url) or check.get("observed_sha") != deployment.get("observed_sha"):
            continue
        method = request[1]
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


#: 自动补证据执行器（DSH Agent）最多启动次数：按 (task_id, attempt) 计。
#: 一次运行可能要很多分钟；用次数上限防止「证据始终补不齐」变成无限派单。
AGENT_MAX_RUNS_PER_ATTEMPT = 2


def scenario_evidence_needed(task: dict) -> bool:
    """这张任务单是否需要**派执行器做场景实测**来补证据。

    仅当：状态 deployed、本轮验收是 awaiting_business_evidence、任务单声明了
    `acceptance.evidence_scenarios`。这些场景要求真实业务动作/多步闭环，通用只读
    探测（decide 的 evidence 通道）不能代替，所以 decide() 仍必须返回 idle——
    这里只告诉服务层：该换一条路，启动「补证据执行器」。
    """
    if not isinstance(task, dict) or task.get("status") != "deployed":
        return False
    if task.get("require_business_evidence") is not True:
        return False
    if (task.get("result") or {}).get("verification_outcome") != AWAITING:
        return False
    return bool((task.get("acceptance") or {}).get("evidence_scenarios"))


def build_agent_prompt(
    task: dict,
    *,
    root: str,
    workdir: str | None = None,
    handoffctl: str | None = None,
) -> str:
    """生成「自动补证据执行器」的提示词（自包含：任务单 + 场景清单 + 交付步骤）。

    只引用任务单里的字段与本地工具位置；不复制任何凭据值。报告必须由执行器在
    dev 实测后写，禁止伪造；未实测的场景宁可不填。
    """
    acc = task.get("acceptance") or {}
    scenarios = acc.get("evidence_scenarios") or {}
    dep = task.get("deployment") or {}
    ctl = handoffctl or "handoffctl"
    tid = task.get("id")
    attempt = task.get("attempt") or 1
    obs_sha = (
        dep.get("observed_sha")
        or dep.get("target_sha")
        or (task.get("result") or {}).get("merge_sha")
        or ""
    )
    report = str(acc.get("report") or "").strip()
    requirement = str(task.get("requirement") or "").strip()

    lines = [
        "你是自动补证据执行器（无人值守）。任务代码已经实现、合并、部署，自动检查已通过；",
        "现在的唯一任务是：在 dev 环境按 `acceptance.evidence_scenarios` 逐场景做真实实测，",
        "写脱敏证据报告，提交并重跑验收。",
        "",
        "## 任务",
        f"- 任务 ID：{tid}",
        f"- 标题：{task.get('title') or ''}",
        f"- attempt：{attempt}",
        f"- 环境：{dep.get('environment') or 'dev'} {dep.get('url') or ''}",
        f"- 本次验收观测到的 dev SHA（observed_sha）：{obs_sha}",
        f"- 交接仓根目录（HANDOFF_ROOT）：{root}",
    ]
    if workdir:
        lines += [f"- 你的临时工作目录：{workdir}（把报告等草稿写在这里，不要改业务仓库代码）"]
    lines += [
        "",
        "## 必验场景（acceptance.evidence_scenarios，每个都要真实实测）",
    ]
    for sid, spec in scenarios.items():
        exp = spec.get("expected") if isinstance(spec, dict) else spec
        lines.append(f"- {sid}：预期 {json.dumps(exp, ensure_ascii=False)}")
    if report:
        lines += ["", "## 证据的硬性要求（来自验收契约 acceptance.report）", report[:4000]]
    if requirement:
        lines += ["", "## 需求（原文，供理解业务规则）", requirement[:6000]]

    lines += [
        "",
        "## 可用资源与硬性规则",
        "- 你继承了本机已有授权：可用环境变量 / `config/local.yaml` 中的 secrets refs / `.handoff-run/secrets` / 交接仓内的脱敏夹具凭据来调用 dev API。",
        "- **绝不**把 Cookie、token、密码、签名 URL、真实客户数据写进报告或日志；报告用脱敏别名。",
        "- 只做真实观测：每个场景标 `true` 必须有本 attempt 的实测支撑；没测到/测不了就**不要**把它写进 scenarios（交付会标待补），并在报告正文写明未覆盖与原因。**不许编造**。",
        "- 不要修改业务仓库代码、不要 commit/push 业务仓、不要改任务单；发现业务缺陷就如实写进报告并停下该场景。",
        "- 变更 dev 数据只限于一次性隔离夹具；尽量可清理，并记录清理/保留情况。",
        f"- 工具：`{ctl} --root \"{root}\" show {tid} --json` 可看完整任务单；`handoffctl` 不在 PATH 时尝试 `D:\\\\handoff\\\\engine\\\\.venv-win\\\\Scripts\\\\handoffctl.exe`。",
        "",
        "## 交付步骤（必须按顺序执行）",
        f"1. 读任务单（show），确认 status=deployed、result.verification_outcome=awaiting_business_evidence、deployment.observed_sha 与上面的 observed_sha 一致；不一致则停下并报告。",
        "2. 逐场景在 dev 做真实 API/SQL/测试实测并记录观测值。",
        f"3. 把脱敏报告写到 {workdir or '.'} 下的一个文件（UTF-8 Markdown）。报告必须包含且仅包含一个 `handoff-evidence` 围栏，内容如：",
        "```handoff-evidence",
        '{"observed_sha":"<上面的 observed_sha>","scenarios":{"<场景ID>":true}}',
        "```",
        "4. 提交证据：`<handoffctl> --root <root> submit-evidence <task_id> --attempt " + str(attempt) + " --from-file <报告文件>`",
        "5. 重跑验收：`<handoffctl> --root <root> deliver <task_id> --json`，看 `result` 是否为 verified。若仍是 awaiting_business_evidence，读 evidence_gap 说明缺哪些场景；可补则继续补。",
        "6. 最后输出简明总结：每个场景的最终布尔值/是否实测；未覆盖的项与原因；提交/验收结果。",
    ]
    return "\n".join(lines) + "\n"


def compose(task: dict, obs: dict, prose: str | None) -> str:
    """拼出最终证据正文：模型的散文（可选）+ 事实块。

    模型输出或旧报告只作引用，不影响引擎对当前事实的判定。
    """
    parts: list[str] = []
    previous = (task.get("result") or {}).get("report") or {}
    previous_body = (previous.get("body") or "").strip()
    parts.append("# 业务证据（attempt " + str(task.get("attempt")) + "，自动采集）\n")

    notes, heading = (prose or "").strip(), "补充分析"
    if (not notes and previous.get("source") in ("runner", "submitted")
            and AUTO_MARKER not in previous_body.partition("\n")[0]
            and has_environment_evidence(previous_body)):
        # Ignore recycled engine summaries, and keep old observations out of this round's gate.
        notes, heading = previous_body, "上一轮分析"
    if notes:
        quoted = "\n".join("> " + line for line in notes[:6000].splitlines())
        parts.append(f"## {heading}（不作为本轮实测）\n" + quoted + "\n")

    if obs.get("source") == "acceptance_checks":
        parts.append(facts_block_from_checks(obs))
    elif obs.get("source") == "requirement_probe":
        parts.append(facts_block_from_endpoints(obs))
    else:
        parts.append(facts_block(obs))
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
