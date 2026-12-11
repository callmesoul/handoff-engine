"""问答式证据采集：出题、解析、合并。

背景：任务要求业务证据，但交付方手上没有观测数据时，直接让模型「写证据」只会
得到一份「未取得」的报告，被验收判待补证据，白跑一轮。所以拆成两段：
先问「缺什么」，人答完再写。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ENGINE_DIR = Path(__file__).resolve().parents[1] / "engine"
if str(ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(ENGINE_DIR))

from handoff_studio import evidence_interview as iv  # noqa: E402


_TASK = {
    "id": "ho-x",
    "title": "部分到账显示已付清",
    "requirement": "核对 detail 与 list 的 status/coverage",
    "deployment": {"environment": "dev", "url": "https://example.test", "observed_sha": "a" * 40},
    "acceptance": {"report": "必须有应用层断言"},
}


# -- 提示词 ---------------------------------------------------------------

def test_prompt_asks_for_questions_not_evidence():
    prompt = iv.build_questions_prompt(_TASK)
    # 关键约束：这一阶段只出题，不写证据正文
    assert "不是" in prompt and "写证据" in prompt
    assert "列出" in prompt and "还缺" in prompt
    assert iv._QUESTIONS_MARKER in prompt
    # 必须给出「怎么取」，否则人不知道怎么做
    assert "怎么取" in prompt


def test_prompt_forbids_credentials():
    prompt = iv.build_questions_prompt(_TASK)
    assert "cookie" in prompt.lower()
    assert "token" in prompt.lower()


def test_prompt_includes_known_answers_and_says_dont_repeat():
    prompt = iv.build_questions_prompt(_TASK, known="已经贴了 detail 响应")
    assert "已经贴了 detail 响应" in prompt
    assert "已经覆盖的不要再问" in prompt


def test_prompt_includes_rejection_to_address_it():
    prompt = iv.build_questions_prompt(_TASK, {"rejection": "前端退回：Pending 查不到"})
    assert "前端退回" in prompt


# -- 解析 -----------------------------------------------------------------

def test_parse_structured_questions():
    raw = (
        "### 问题\n"
        "1. 问题：detail 的 data.status 是什么 | 为什么需要：判定状态 | 怎么取：Network 复制响应\n"
        "2. 问题：pending 列表能否查到 | 为什么需要：验证筛选 | 怎么取：切 Pending 搜索\n"
    )
    items = iv.parse_questions(raw)
    assert len(items) == 2
    assert items[0]["question"] == "detail 的 data.status 是什么"
    assert items[0]["why"] == "判定状态"
    assert items[0]["how"] == "Network 复制响应"


def test_parse_returns_empty_when_data_is_complete():
    assert iv.parse_questions("### 问题\n无（数据已齐备）") == []


def test_parse_strips_markdown_fence():
    raw = "```markdown\n### 问题\n1. 问题：x | 怎么取：y\n```"
    items = iv.parse_questions(raw)
    assert len(items) == 1
    assert items[0]["question"] == "x"


def test_parse_tolerates_loose_format():
    """模型未必严格照格式写；只要像问题就收下，别让人重来。"""
    items = iv.parse_questions("### 问题\n- 请提供 paid 列表的响应\n")
    assert len(items) == 1
    assert "paid" in items[0]["question"]


def test_parse_caps_question_count():
    raw = "### 问题\n" + "\n".join(
        f"{i}. 问题：q{i} | 怎么取：y" for i in range(1, 12)
    )
    assert len(iv.parse_questions(raw)) <= iv.MAX_QUESTIONS


def test_parse_empty_input():
    assert iv.parse_questions("") == []
    assert iv.parse_questions(None) == []


# -- 合并 -----------------------------------------------------------------

def test_merge_keeps_question_with_answer():
    """答案必须带问题：否则模型会把 A 接口的响应当成 B 接口的证据。"""
    merged = iv.merge_answers(None, [{"question": "detail 响应？", "answer": '{"status":"pending"}'}])
    assert "detail 响应？" in merged
    assert '"status":"pending"' in merged


def test_merge_skips_blank_answers():
    merged = iv.merge_answers(None, [{"question": "a", "answer": "   "}])
    assert merged == ""


def test_merge_accumulates_previous_rounds():
    first = iv.merge_answers(None, [{"question": "q1", "answer": "a1"}])
    second = iv.merge_answers(first, [{"question": "q2", "answer": "a2"}])
    assert "a1" in second and "a2" in second
    # 第二轮的问题编号接着往后排，不会被覆盖
    assert second.index("a1") < second.index("a2")


def test_merge_with_no_qa_returns_known():
    assert iv.merge_answers("已有内容", []) == "已有内容"
