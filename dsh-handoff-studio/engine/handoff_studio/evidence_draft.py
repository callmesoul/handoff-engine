"""AI 证据草稿：用一个（可选的）模型+思考档位把任务事实写成脱敏业务证据。

## 它解决的是什么

`handoffctl submit-evidence` 要求交付方交一篇**脱敏业务证据**：根因、依据、
可复跑的测试与逐项预期/实际、未覆盖项。手工写这件事有两个稳定的失败模式：

1. 写成了「测试通过」的复述。验收要的是**为什么这证明修好了**，不是 PASS 列表。
2. 把不该进交接仓的东西写进去（cookie、token、收据链接、客户身份）。

所以这一层只做两件事，两件都必须做对：

    build_prompt()  把任务、验收契约、已观测事实喂给模型，并明确禁止推测
    from_report()   把模型吐回来的正文**再过一遍引擎自己的脱敏**，越界就拒绝

## 为什么不在这层调用模型

模型的调用方式（bridge HTTP、流式、provider 路由）全在 runner/插件那侧，
本模块保持**纯函数**：不碰网络、不碰磁盘、不读时钟。这样它能被单测完整覆盖，
也不会让「生成证据」这条路径意外持有 bridge token。

真正的编排在 `service.generate_evidence()`：它负责取 task、调模型、落盘、
再走 `submit-evidence` + `deliver`。
"""
from __future__ import annotations

import re

#: 与引擎 `acceptance_report.MAX_LENGTH` 对齐；此处独立声明，避免 studio 在
#: 引擎升级时因为常量改名直接 ImportError。
MAX_LENGTH = 12_000

#: 证据正文的最小长度。短于这个长度的「证据」几乎必然是「已通过」之类的敷衍，
#: 与其提交后被 deliver 打回 awaiting_business_evidence，不如当场说清楚。
MIN_LENGTH = 200

#: 只要正文里出现这些，就说明模型把不该进交接仓的东西写进来了。
#: 这里覆盖三类：会话凭据、签名地址、以及凭据文件路径。
#:
#: **占位符不算命中**：证据正文必须能让人复跑，所以几乎必然要写
#: `Authorization: Bearer $TOKEN` 这类调用示例。旧实现把这种示例也当成凭据
#: 直接拒绝，于是「AI 生成证据」永远提交不上——正文生成成功（几千字符），
#: 提交时被 `ok=False` 挡掉，面板只看到一句「包含不得入库的内容」，任务则
#: 一直停在 deployed/awaiting_business_evidence（ho-20261211-01M9HH30H6NJ7CFC9VVNAE67PX
#: 就是这样卡住的）。判据因此改成「命中的那一段是不是真凭据」：`$VAR`、
#: `<token>`、`{token}`、`YOUR_TOKEN` 这类明显是占位符，放行；剩下的照旧拒绝。
_PLACEHOLDER = re.compile(
    r"""(?ix)
    ^(?:
        \$[A-Za-z_][A-Za-z0-9_]*          # $TOKEN / ${TOKEN}
        | \$\{[A-Za-z_][A-Za-z0-9_]*\}
        | <[^<>]{1,40}>                   # <token> / <your-token>
        | \{[^{}]{1,40}\}                 # {token}
        | \[[^\[\]]{1,40}\]               # [token]
        | x{3,} | \*{3,} | \.{3,}         # xxx / *** / ...
        | (?:your|my|the)[-_]?\w*         # YOUR_TOKEN
        | (?:token|bearer|redacted|placeholder|apikey|api[-_]?key|cookie)
    )$
    """
)

_FORBIDDEN = (
    (re.compile(r"(?i)\b(?:set-)?cookie\s*[:=]\s*(\S*)"), "Cookie 头"),
    (re.compile(r"(?i)\bauthorization\s*:\s*bearer\s*(\S*)"), "Authorization 头"),
    (re.compile(r"(?i)\bbearer\s+(\S{16,})"), "Bearer 令牌"),
    (re.compile(r"\bdropspot_[a-z_]*session\s*="), "会话 cookie 键值"),
    (
        re.compile(r"(?i)\b(?:access_token|refresh_token|id_token|api[_-]?key|secret)\s*[:=]\s*(\S{8,})"),
        "凭据键值",
    ),
    (re.compile(r"(?i)X-Goog-(?:Signature|Credential|Expires)"), "签名 URL 参数"),
    (re.compile(r"(?i)\bsigned[-_]?url\b"), "签名地址"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\."), "JWT"),
    (re.compile(r"(?i)\.handoff-run[\\/]secrets[\\/]"), "凭据文件路径"),
    (re.compile(r"(?i)\b(?:saas-test-session|HANDOFF_NOTIFY_SECRET|DOCS_API_KEY)\b"), "凭据名"),
)

#: 这些规则捕获「值」的那一段；值若是占位符就放行（见 _PLACEHOLDER）。
_VALUE_RULES = frozenset({"Cookie 头", "Authorization 头", "Bearer 令牌", "凭据键值"})

#: 模型爱写的「套话结论」。这些不是证据，出现得越多越说明它在凑字数。
#: 不是硬错误（人可能真这么写），但会作为提示带回面板。
_PLATITUDE = (
    "已完全验证", "一切正常", "无任何问题", "全部通过，可以上线",
    "测试通过，功能正常", "没有问题",
)

_SECTION_HINTS = ("根因", "证据", "未覆盖", "结论")


def build_prompt(task: dict, facts: dict | None = None) -> str:
    """把任务与已观测事实拼成给模型的提示词。

    `facts` 是面板/引擎已经掌握的事实（部署 SHA、检查结果、本轮证据要求等）。
    它们**不是**让模型转述的素材，而是让它在此之上写判断依据的锚点。
    """
    facts = facts or {}
    acceptance = task.get("acceptance") or {}
    report_contract = str(acceptance.get("report") or "").strip()
    checks = acceptance.get("checks") or []
    deployment = task.get("deployment") or {}
    result = task.get("result") or {}
    require = task.get("require_business_evidence") is True

    lines = [
        "你在为一单前后端交接任务撰写**脱敏业务证据**正文。只输出证据正文（Markdown），不要 JSON、不要代码围栏、不要自我介绍。",
        "",
        "## 任务",
        f"- 任务 ID：{task.get('id')}",
        f"- 标题：{task.get('title')}",
        f"- 目标仓库：{(task.get('target') or {}).get('repo')}@{(task.get('target') or {}).get('base_ref')}",
        f"- 状态：{task.get('status')}；attempt：{task.get('attempt')}",
    ]
    if deployment.get("target_sha"):
        lines.append(f"- 部署目标 SHA：{deployment.get('target_sha')}")
    if deployment.get("observed_sha"):
        lines.append(f"- 环境实测 SHA：{deployment.get('observed_sha')}")
    if deployment.get("url"):
        lines.append(f"- 环境：{deployment.get('environment')}（{deployment.get('url')}）")

    requirement = str(task.get("requirement") or "").strip()
    if requirement:
        lines += ["", "## 需求（原文）", requirement]

    if require and report_contract:
        lines += ["", "## 本轮证据的硬性要求（来自验收契约）", report_contract]

    if checks:
        lines += ["", "## 自动检查结果（只证明环境/版本，不等于业务验收）"]
        for item in checks:
            lines.append(f"- {item.get('id')}：{item.get('status')}（severity={item.get('severity')}）")
            if item.get("observed_sha"):
                lines.append(f"  - observed_sha={item.get('observed_sha')}")

    if result.get("report") and isinstance(result["report"], dict):
        prev = str(result["report"].get("body") or "").strip()
        if prev:
            lines += [
                "",
                "## 上一轮已提交的证据（本轮不要照抄；如果它被退回过，说明它哪里不足）",
                prev[:4000],
            ]

    if facts.get("rejection"):
        lines += ["", "## 退回意见（必须正面回应）", str(facts["rejection"])[:2000]]

    if facts.get("commit_log"):
        lines += ["", "## 与修复相关的提交", str(facts["commit_log"])[:1500]]

    if facts.get("diff_stat"):
        lines += ["", "## 改动范围", str(facts["diff_stat"])[:1500]]

    if facts.get("test_output"):
        lines += ["", "## 本轮实测测试输出（原样摘录，不要改写结论）", str(facts["test_output"])[:4000]]

    if facts.get("revs"):
        lines += ["", "## 复查用的授权测试数据编号", str(facts["revs"])[:800]]

    lines += [
        "",
        "## 写作要求（逐条遵守）",
        "1. 开头即写**根因**，并给出代码/SQL/配置层面的依据；不要写「已修复」就完事。",
        "2. 测试证据必须能复跑：写出确切命令、测试名，以及**逐项预期与实际**。",
        "3. 明确区分「已验证」和「未验证」。走查不了、拿不到会话、没连上库，都要写清楚原因，**不得用推测填空**。",
        "4. 如果上一轮证据被退回，必须正面回应退回意见，并说明这一轮哪里不同。",
        "5. 只写脱敏事实：**禁止**出现 cookie、token、密码、签名 URL、客户身份、收据链接、凭据文件路径。",
        "6. 结论要诚实：证据不足以判验收通过时，就写不足以判通过以及还缺什么。",
        "7. 篇幅控制在 8000 字符以内，Markdown 小标题分节（根因 / 证据 / 未覆盖 / 结论）。",
    ]
    return "\n".join(lines)


def _strip_fence(raw: str) -> str:
    """模型经常把正文裹在 ```markdown 里；剥掉围栏但保留内容。"""
    text = (raw or "").strip()
    if not text.startswith("```"):
        return text
    lines = text.splitlines()
    if len(lines) < 2:
        return text
    if not lines[-1].strip().startswith("```"):
        return text
    first = lines[0].strip()
    if first[3:].strip().lower() not in ("", "markdown", "md"):
        return text
    return "\n".join(lines[1:-1]).strip()


def violations(body: str) -> list[str]:
    """返回正文里命中的禁写项（人类可读名），空列表表示没命中。

    对「键值型」规则（Cookie / Authorization / Bearer / 凭据键值）额外看捕获到的
    值：`$TOKEN`、`<token>`、`YOUR_TOKEN` 这类占位符放行——证据正文必须能复跑，
    写调用示例是正常且必要的，不该因此提交不上。真实凭据仍然照旧拒绝。
    """
    text = body or ""
    hits: list[str] = []
    for pattern, label in _FORBIDDEN:
        for match in pattern.finditer(text):
            if label in _VALUE_RULES:
                value = (match.group(1) if match.groups() else "").strip()
                # 空值（`Authorization: Bearer` 后面什么都没有）没有泄露风险，放行。
                if value and not _PLACEHOLDER.match(value):
                    if label not in hits:
                        hits.append(label)
                    break
                continue
            if label not in hits:
                hits.append(label)
            break
    return hits


def platitudes(body: str) -> list[str]:
    """正文里的套话，用于提示（不阻断）。"""
    text = body or ""
    return [word for word in _PLATITUDE if word in text]


def from_report(raw: str, *, task: dict | None = None) -> dict:
    """把模型输出规整成可提交的证据正文。

    返回 `{"ok": bool, "body": str, "error": str|None, "warnings": [str]}`。
    **不做静默修补**：命中禁写项就直接拒绝并说明命中了什么，让面板把问题
    暴露给人，而不是替人「擦干净」后假装合规——那正是把凭据送进交接仓的路。
    """
    body = _strip_fence(raw)
    warnings: list[str] = []
    if not body:
        return {"ok": False, "body": "", "error": "模型没有产出正文", "warnings": warnings}

    hits = violations(body)
    if hits:
        return {
            "ok": False,
            "body": body,
            "error": "证据正文包含不得入库的内容：" + "、".join(hits) + "。请先删除后重试。",
            "warnings": warnings,
        }
    if len(body) > MAX_LENGTH:
        return {
            "ok": False,
            "body": body,
            "error": f"证据正文 {len(body)} 字符，超过上限 {MAX_LENGTH}",
            "warnings": warnings,
        }
    if len(body) < MIN_LENGTH:
        return {
            "ok": False,
            "body": body,
            "error": f"证据正文只有 {len(body)} 字符，不足 {MIN_LENGTH}，不像可验收的证据",
            "warnings": warnings,
        }

    missing = [name for name in _SECTION_HINTS if name not in body]
    if missing:
        warnings.append("正文缺少这些小节提示：" + "、".join(missing))
    soft = platitudes(body)
    if soft:
        warnings.append("正文含结论性套话，建议替换为可核对的事实：" + "、".join(soft))
    if task is not None and task.get("require_business_evidence") is True:
        if "未验证" not in body and "未覆盖" not in body:
            warnings.append("要求业务证据的任务未写明「未覆盖项」，deliver 很可能仍判待补证据")
        # 与引擎侧同一套判据（acceptance_report.lacks_observed_evidence）：
        # 「如实说明拿不到证据」是诚实的，但它仍然不能通过验收——deliver 会
        # 直接判 awaiting_business_evidence。生成阶段就说清楚，省得提交后才发现。
        if not _observed_fact(body):
            warnings.append(
                "正文没有真实环境观测（status / coverage / allowedActions / paymentId 等），"
                "按验收门槛这份证据不足以判通过"
            )
        if _self_reported_gap(body):
            warnings.append(
                "正文自述「未能取得 / 401 / 走查不了」，验收会判待补证据——"
                "这不算失败，但任务不会进 verified"
            )
    return {"ok": True, "body": body, "error": None, "warnings": warnings}


#: 与引擎 `acceptance_report` 的两组正则保持一致（此处独立副本，避免 studio
#: 依赖引擎私有实现；判据漂移时以引擎为准）。
_NO_EVIDENCE = re.compile(
    r"(?i)(?:未能?取[得到]|未取得|拿不到|未拿到|无法(?:走查|取得|访问|完成|核对|复现)"
    r"|走查不了|没有(?:取得|拿到)|全部\s*(?:返回\s*)?\d{3}|HTTP\s*40[13]"
    r"|返回\s*401|未能完成|尚未执行|not\s+captured|unable\s+to\s+(?:access|verify))"
)
_ENV_FACT = re.compile(
    r"(?i)(?:\bstatus\s*[=:]\s*\"?(?:pending|paid|cancelled|refunded)\"?"
    r"|coverage(?:\.[a-z_]+)?\s*[=:]\s*\"?(?:PARTIAL|PAID|UNPAID)\"?"
    r"|\bremainingAmount\b|\ballowedActions\b|\bbankReceipts\b"
    r"|observed_sha\s*[=:]?\s*[0-9a-f]{40}"
    r"|paymentId\s*[=:]\s*\d+)"
)


def _observed_fact(body: str) -> bool:
    return bool(_ENV_FACT.search(body or ""))


def _self_reported_gap(body: str) -> bool:
    return bool(_NO_EVIDENCE.search(body or ""))
