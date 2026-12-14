from __future__ import annotations

import re

from .evidence_draft import _strip_fence

# -- 问答式采集 ---------------------------------------------------------------
#
# 场景：任务要求业务证据，但交付方手上**没有**这些观测数据（拿不到会话、接口
# 401、不知道要贴什么）。这时让模型一次性写成证据，只会得到一份「未取得」的
# 报告——被验收判待补证据，白跑一轮。
#
# 所以这里把生成拆成两段：
#
#     build_questions()  模型只负责**判断缺什么、该向人要什么**，输出结构化问题
#     merge_answers()    把人答上来的内容并进事实集，再走原来的 build_prompt
#
# 为什么让模型出题而不是写死清单：不同任务要的观测完全不同（有的要 HTTP 响应、
# 有的要 SQL 结果、有的要测试输出）。写死清单会问一堆不相关的问题，人就不答了。

#: 提问阶段最多一次问几个。问太多人会放弃；问太少要多轮。
MAX_QUESTIONS = 5

_QUESTIONS_MARKER = "### 问题"


def build_questions_prompt(task: dict, facts: dict | None = None,
                           known: str | None = None) -> str:
    """构造「请列出还缺哪些观测数据」的提示词。

    `known` 是人已经提供的内容（可能是上一轮的问答记录）。模型必须只在
    **尚未覆盖**的地方提问，否则会反复问同一件事。
    """
    facts = facts or {}
    acceptance = task.get("acceptance") or {}
    report_contract = str(acceptance.get("report") or "").strip()
    deployment = task.get("deployment") or {}

    lines = [
        "你在协助收集一份**业务验收证据**所需的真实观测数据。",
        "你的任务**不是**写证据，而是列出「还缺哪些数据」，让人类去取。",
        "",
        "## 任务",
        f"- 任务 ID：{task.get('id')}",
        f"- 标题：{task.get('title')}",
        f"- 环境：{deployment.get('environment')}（{deployment.get('url')}）",
    ]
    if deployment.get("observed_sha"):
        lines.append(f"- 环境实测 SHA：{deployment.get('observed_sha')}")

    requirement = str(task.get("requirement") or "").strip()
    if requirement:
        lines += ["", "## 需求（原文）", requirement[:6000]]

    if report_contract:
        lines += ["", "## 证据的硬性要求（来自验收契约）", report_contract[:3000]]

    if facts.get("rejection"):
        lines += ["", "## 退回意见（这些是必须被证据正面回应的点）", str(facts["rejection"])[:2000]]

    if known and known.strip():
        lines += [
            "",
            "## 人类已经提供的内容",
            known.strip()[:8000],
            "",
            "**已经覆盖的不要再问。**",
        ]

    lines += [
        "",
        "## 输出格式（严格遵守，不要输出别的）",
        "只输出下面这种格式的问题列表，最多 " + str(MAX_QUESTIONS) + " 条。",
        "",
        _QUESTIONS_MARKER,
        "1. 问题：<一句话问清要什么> | 为什么需要：<它支撑证据的哪一条> | 怎么取：<具体操作，如「打开 DevTools Network，复制 review/detail 的响应 JSON」>",
        "2. 问题：... | 为什么需要：... | 怎么取：...",
        "",
        "## 提问规则",
        "1. 只问**人类手上真的能有**的东西。不要问需要你访问系统的内容。",
        "2. **不要**索取 cookie、token、密码、客户姓名、手机号、邮箱、收据链接；这些会被拒绝写入证据。",
        "3. 每个问题必须说明「怎么取」，让人能直接照做。",
        "4. 如果验收契约要求的观测全部已被覆盖，只输出一行：",
        "   " + _QUESTIONS_MARKER,
        "   无（数据已齐备）",
        "5. 问题要具体到字段，例如「detail 响应里 data.status 的值」，不要问「接口正常吗」。",
    ]
    return "\n".join(lines)


def parse_questions(raw: str) -> list[dict]:
    """把模型输出解析成 [{"question","why","how"}]。

    容错优先：模型未必严格照格式写。只要某一行看起来是个问题，就收下，
    缺的字段留空由界面兜底显示。**解析失败不抛异常**——宁可让人多看一眼，
    也不要因为格式没对齐就让人重来一遍。
    """
    text = _strip_fence(raw or "")
    if not text.strip():
        return []
    lines = text.splitlines()
    # 从标记行之后开始；没有标记就整段扫
    start = 0
    for i, line in enumerate(lines):
        if line.strip().startswith(_QUESTIONS_MARKER):
            start = i + 1
            break
    body = "\n".join(lines[start:])
    if re.match(r"^\s*无[（(]?数据已齐备", body.strip()):
        return []

    items: list[dict] = []
    # 逐行找「1. 问题：... | 为什么需要：... | 怎么取：...」
    for line in body.splitlines():
        raw_line = line.strip()
        if not raw_line:
            continue
        # 去掉前导编号 1. / 1) / -
        stripped = re.sub(r"^\s*(?:[-*]|\d+[.)、])\s*", "", raw_line)
        if not stripped:
            continue
        parts = [p.strip() for p in stripped.split("|")]
        entry = {"question": "", "why": "", "how": ""}
        for part in parts:
            low = part
            if re.match(r"^(?:问题|问)[:：]", low):
                entry["question"] = re.sub(r"^(?:问题|问)[:：]\s*", "", low).strip()
            elif re.match(r"^为什么需要[:：]", low):
                entry["why"] = re.sub(r"^为什么需要[:：]\s*", "", low).strip()
            elif re.match(r"^(?:怎么取|如何取|取法)[:：]", low):
                entry["how"] = re.sub(r"^(?:怎么取|如何取|取法)[:：]\s*", "", low).strip()
            elif not entry["question"]:
                entry["question"] = low
        if entry["question"] and entry["question"] not in ("无（数据已齐备）",):
            items.append(entry)
        if len(items) >= MAX_QUESTIONS:
            break
    return items


def merge_answers(known: str | None, qa: list[dict]) -> str:
    """把「问题 → 回答」并成一段可回灌给模型的文本。

    保留问题原文：模型需要知道答案对应哪个问题，否则会把 A 接口的响应当成
    B 接口的证据。
    """
    blocks: list[str] = []
    if known and known.strip():
        blocks.append(known.strip())
    for i, item in enumerate(qa or [], 1):
        answer = str(item.get("answer") or "").strip()
        if not answer:
            continue
        q = str(item.get("question") or "").strip()
        blocks.append(f"### 问答 {i}\n问：{q}\n答：\n{answer}")
    return "\n\n".join(blocks)
