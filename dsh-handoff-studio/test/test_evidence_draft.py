"""evidence_draft 的纯函数测试：提示词构建 + 模型产出的脱敏/长度校验。

这里**不**mock 模型：本模块刻意不碰网络，所有校验都对着字符串做，所以测试
就是它的全部行为证明。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ENGINE_DIR = Path(__file__).resolve().parents[1] / "engine"
if str(ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(ENGINE_DIR))

from handoff_studio import evidence_draft as ev  # noqa: E402


def _task(**over):
    task = {
        "id": "ho-test-0001",
        "title": "部分到账后详情显示已付清",
        "status": "deployed",
        "attempt": 3,
        "target": {"repo": "acme/api", "base_ref": "develop"},
        "deployment": {
            "target_sha": "a" * 40,
            "observed_sha": "b" * 40,
            "environment": "dev",
            "url": "https://api.example.test",
        },
        "acceptance": {
            "report": "必须提交根因、可复跑测试与未覆盖项",
            "checks": [
                {"id": "version", "status": "passed", "severity": "blocking", "observed_sha": "b" * 40}
            ],
        },
        "result": {},
        "require_business_evidence": True,
        "requirement": "部分到账必须投影为 pending",
    }
    task.update(over)
    return task


# -- build_prompt ---------------------------------------------------------


def test_prompt_carries_task_facts():
    prompt = ev.build_prompt(_task())
    assert "ho-test-0001" in prompt
    assert "acme/api@develop" in prompt
    assert "b" * 40 in prompt
    # 契约原文必须进去，否则模型不知道要回应什么
    assert "必须提交根因" in prompt
    # /version 只能当环境检查，提示词里要明说
    assert "不等于业务验收" in prompt


def test_prompt_forbids_credentials_and_asks_for_unverified():
    prompt = ev.build_prompt(_task())
    assert "禁止" in prompt and "cookie" in prompt
    assert "未验证" in prompt


def test_prompt_includes_rejection_and_previous_report():
    task = _task(result={"report": {"body": "上一轮说已修复", "source": "submitted", "attempt": 2}})
    prompt = ev.build_prompt(task, {"rejection": "前端验收不通过：Pending 无数据"})
    assert "前端验收不通过" in prompt
    assert "上一轮说已修复" in prompt
    assert "不得作为本轮实测证据" in prompt


@pytest.mark.parametrize("source", ["engine", None])
def test_prompt_excludes_automated_and_unattributed_report_bodies(source):
    task = _task(result={"report": {"body": "不可当作本轮实测", "source": source, "attempt": 3}})
    assert "不可当作本轮实测" not in ev.build_prompt(task)


def test_prompt_includes_this_attempts_runner_report():
    task = _task(result={"report": {"body": "同轮已验证的事实", "source": "runner", "attempt": 3}})
    prompt = ev.build_prompt(task)
    assert "本轮已有共享报告" in prompt
    assert "同轮已验证的事实" in prompt


def test_prompt_survives_minimal_task():
    """缺字段的任务也不能把提示词构建炸掉（面板会对各种状态打开弹窗）。"""
    prompt = ev.build_prompt({"id": "x"})
    assert "x" in prompt


# -- from_report：拦禁写项 ------------------------------------------------


@pytest.mark.parametrize(
    "leak",
    [
        "Cookie: dropspot_saas_session=abc",
        "Authorization: Bearer abcdefghijklmnopqrstuvwxyz",
        "https://x.test/a?X-Goog-Signature=deadbeef",
        "token=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig",
        ".handoff-run/secrets/saas-test-session",
        "cookie 值见 HANDOFF_NOTIFY_SECRET",
        "api_key: sk-live-abcdefgh",
    ],
)
def test_from_report_rejects_leaks(leak):
    body = "## 根因\n" + leak + "\n## 证据\n" + "x" * 300
    result = ev.from_report(body)
    assert result["ok"] is False
    assert "不得入库" in result["error"]


def test_from_report_accepts_clean_body():
    body = (
        "## 根因\norders 联表缺 product_type IS NULL，导致 review_partial 恒为 FALSE，"
        "列表/详情把资金已到账当成订单已付清，pending 筛选因此漏行。\n"
        "## 证据\n- go test ./service/payment -run TestX：PASS\n"
        "- 反向对照：在修复前基线上同用例 FAIL（expected pending / actual paid）\n"
        "## 未覆盖项\n- dev 会话失效，未取得订单 86 实测。\n"
        "## 结论\n证据不足以判通过。\n"
    )
    result = ev.from_report(body)
    assert result["ok"] is True
    assert result["error"] is None
    assert result["body"].startswith("## 根因")


def test_from_report_strips_markdown_fence():
    body = "```markdown\n## 根因\n联表缺 NULL 分支。" + "y" * 300 + "\n```"
    result = ev.from_report(body)
    assert result["ok"] is True
    assert not result["body"].startswith("```")
    assert result["body"].startswith("## 根因")


def test_from_report_keeps_unfamiliar_fence_untouched():
    """不是 markdown/md 的围栏（比如 ```json）应当原样保留并被长度检查处理。"""
    body = "```json\n{}" + "z" * 300 + "\n```"
    result = ev.from_report(body)
    assert result["body"].startswith("```json")


# -- from_report：长度与质量 ----------------------------------------------


def test_from_report_rejects_empty():
    result = ev.from_report("   ")
    assert result["ok"] is False
    assert "没有产出" in result["error"]


def test_from_report_rejects_too_short():
    result = ev.from_report("已通过")
    assert result["ok"] is False
    assert "不足" in result["error"]


def test_from_report_rejects_too_long():
    result = ev.from_report("## 根因\n" + "a" * (ev.MAX_LENGTH + 1))
    assert result["ok"] is False
    assert "超过上限" in result["error"]


def test_from_report_warns_on_missing_sections_and_platitude():
    body = "已完全验证，一切正常。" + "x" * 300
    result = ev.from_report(body)
    assert result["ok"] is True
    joined = " ".join(result["warnings"])
    assert "缺少" in joined
    assert "套话" in joined


def test_from_report_warns_when_no_unverified_section_for_evidence_task():
    body = "## 根因\n联表缺 NULL。" + "x" * 300
    result = ev.from_report(body, task=_task(require_business_evidence=True))
    assert result["ok"] is True
    assert any("未覆盖项" in item for item in result["warnings"])


def test_from_report_no_evidence_warning_for_plain_task():
    body = "## 根因\n联表缺 NULL。" + "x" * 300
    result = ev.from_report(body, task=_task(require_business_evidence=False))
    assert not any("未覆盖项" in item for item in result["warnings"])


def test_violations_and_platitudes_are_reported_separately():
    assert ev.violations("干净正文") == []
    assert ev.violations("Cookie: a=b") == ["Cookie 头"]
    assert ev.platitudes("一切正常") == ["一切正常"]


# -- 验收门槛预警 -------------------------------------------------------------
#
# 引擎侧 acceptance_report.lacks_observed_evidence 才是最终判据；studio 这层
# 提前给出同样的信号，避免「生成 → 提交 → 才被判待补证据」的往返。

_PAD = "补充说明：本次只做了隔离环境测试，未接触 dev 真实数据，也未核对付款记录。" * 4

_GAP_BODY = (
    "## 根因\n联表条件缺少 product_type IS NULL，导致 review_partial 恒为 FALSE，"
    "列表与详情把资金已到账误判为订单已付清，pending 筛选因此漏行。\n"
    "## 证据\n" + _PAD + "\n已尝试 dev 走查 4 次，全部 HTTP 401，未能取得响应。\n"
    "## 未覆盖项\n订单 86 未取得实测。\n## 结论\n证据不足。\n"
)

_OBSERVED_BODY = (
    "## 根因\n联表条件缺少 product_type IS NULL，导致 review_partial 恒为 FALSE。\n"
    "## 证据\n" + _PAD + "\n"
    "POST /v1/payment/review/detail {paymentId: 86}\n"
    "status: pending\ncoverage.state: PARTIAL\nremainingAmount: 188\n"
    "allowedActions: [apply]\n"
    "## 未覆盖项\n无。\n## 结论\n与需求一致。\n"
)


def test_self_reported_gap_warns_but_still_returns_ok():
    """自述拿不到证据：正文本身可入库（ok=True），但必须预警不会 verified。"""
    task = {"require_business_evidence": True, "attempt": 1}
    result = ev.from_report(_GAP_BODY, task=task)
    assert result["ok"] is True
    joined = " ".join(result["warnings"])
    assert "真实环境观测" in joined
    assert "待补证据" in joined


def test_observed_body_does_not_raise_the_gate_warning():
    task = {"require_business_evidence": True, "attempt": 1}
    result = ev.from_report(_OBSERVED_BODY, task=task)
    assert result["ok"] is True
    joined = " ".join(result["warnings"])
    assert "真实环境观测" not in joined
    assert "待补证据" not in joined


def test_gate_warnings_only_apply_to_evidence_required_tasks():
    result = ev.from_report(_GAP_BODY, task={"require_business_evidence": False})
    assert result["ok"] is True
    joined = " ".join(result["warnings"])
    assert "真实环境观测" not in joined


def test_expected_403_and_optional_limitations_do_not_trigger_gate_warning():
    body = ("## 根因\n" + "该场景覆盖匿名用户访问业务接口。" * 15
            + "\n## 证据\n预期 HTTP 403。实际 HTTP 403。\n## 未覆盖项\n可选老入口尚未执行。\n## 结论\n符合预期。")
    result = ev.from_report(body, task={"require_business_evidence": True})
    assert result["ok"] is True
    assert not any("待补证据" in message for message in result["warnings"])


def test_complete_short_structured_block_is_accepted():
    sha = "a" * 40
    task = {"require_business_evidence": True, "deployment": {"observed_sha": sha},
            "acceptance": {"evidence_scenarios": {"denied": {"expected": 403}}}}
    body = '```handoff-evidence\n{"observed_sha":"' + sha + '","scenarios":{"denied":403}}\n```'
    assert len(body) < ev.MIN_LENGTH
    result = ev.from_report(body, task=task)
    assert result["ok"] is True
    assert not any("待补证据" in message for message in result["warnings"])
