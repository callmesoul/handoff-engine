"""generate_evidence 的行为测试：提交门槛、已有正文不调模型、脱敏拦截、提交走引擎。

用最小假服务：不起 HTTP、不打 bridge、不碰远端仓库。重点钉住三件容易退化的事：

  1. 不给 body 时绝不静默提交（submit 默认 False）
  2. 给了 body 就不调模型（人改过的内容不能被重新生成冲掉）
  3. 正文违规/过短时拒绝提交，且**不写**交接仓
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

import pytest

ENGINE_DIR = Path(__file__).resolve().parents[1] / "engine"
ENGINE_SRC = Path(__file__).resolve().parents[1].parent / "src"
for extra in (str(ENGINE_SRC), str(ENGINE_DIR)):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import handoff_studio.service as studio  # noqa: E402
from handoff.errors import ConfigError, ConflictError  # noqa: E402
from handoff_studio import evidence_draft as ev  # noqa: E402

_CLEAN = (
    "## 根因\n联表缺 product_type IS NULL，review_partial 恒为 FALSE，"
    "列表与详情把资金到账当成订单付清，pending 筛选因此漏行。\n"
    "## 证据\n- go test ./service/payment -run TestX：PASS\n"
    "- 反向对照：修复前基线同用例 FAIL（expected pending / actual paid）\n"
    "## 未覆盖项\n- dev 会话失效，未取得订单 86 实测。\n"
    "## 结论\n证据不足以判通过。\n"
)


def _task(status="deployed", attempt=3, require=True, **over):
    task = {
        "id": "ho-ev-1",
        "title": "部分到账显示已付清",
        "status": status,
        "attempt": attempt,
        "require_business_evidence": require,
        "target": {"repo": "acme/api", "base_ref": "develop"},
        "deployment": {"target_sha": "a" * 40, "observed_sha": "b" * 40},
        "acceptance": {"report": "必须给根因与未覆盖项", "checks": []},
        "result": {},
    }
    task.update(over)
    return task


class _FakeStore:
    def __init__(self, task):
        self.task = dict(task)
        self.task.setdefault("result", {})

    def peek(self, task_id):
        return dict(self.task)

    def events(self, task_id):
        return []


def _svc(task, *, submitted=None, generated=None):
    """最小假服务。

    `generated` 是假装模型返回的文本；`submitted` 记录 _submit_evidence_text
    收到的正文（不真写交接仓）。
    """

    class FakeService(studio.StudioService):
        def __init__(self):
            self._store_obj = _FakeStore(task)
            self.submitted = submitted if submitted is not None else []
            self.model_calls = []

        def _store(self, *, push=True):
            return self._store_obj

        def _studio_state(self):
            return {"provider": "prov", "model": "mod", "effort": "high"}

        def _dispatch_target(self, model, provider, effort):
            return (model or "mod"), (provider or "prov"), (effort or "high")

        def _evidence_rejection(self, task):
            return ""

        def _draft_with_model(self, task, *, model, provider, effort, facts):
            self.model_calls.append((model, provider, effort))
            draft = ev.from_report(generated or _CLEAN, task=task)
            return {
                "id": task["id"],
                "attempt": task["attempt"],
                "status": task["status"],
                "model": model,
                "provider": provider,
                "effort": effort,
                "body": draft["body"],
                "length": len(draft["body"]),
                "ok": draft["ok"],
                "error": draft["error"],
                "warnings": draft["warnings"],
                "generated": True,
                "submitted": False,
                "deliver": None,
            }

        def _submit_evidence_text(self, task_id, body, *, attempt):
            assert attempt == self._store(push=False).peek(task_id)["attempt"]
            self.submitted.append(body)
            return {"id": task_id, "revision": 9}

        def deliver(self, task_id, force=False):
            return {"result": "verified"}

    return FakeService()


# -- 草稿（不提交） -------------------------------------------------------


def test_draft_only_does_not_submit():
    svc = _svc(_task())
    out = svc.generate_evidence("ho-ev-1", model="mod", provider="prov", effort="high")
    assert out["ok"] is True
    assert out["submitted"] is False
    assert svc.submitted == []
    assert "根因" in out["body"]


def test_draft_reports_model_and_effort_used():
    svc = _svc(_task())
    out = svc.generate_evidence("ho-ev-1", model="m2", provider="p2", effort="low")
    assert (out["model"], out["provider"], out["effort"]) == ("m2", "p2", "low")
    assert svc.model_calls == [("m2", "p2", "low")]


def test_missing_model_is_rejected_before_any_call():
    """没有成对 provider/model 时，_call_model 必须当场拒绝、不发请求。

    模型校验现在住在 `_call_model`（生成与问答共用那一段），所以直接测它。
    """

    class OnlyGuard:
        _studio_state = staticmethod(lambda: {"provider": None, "model": None, "effort": None})
        _dispatch_target = staticmethod(lambda model, provider, effort: (None, None, None))

    with pytest.raises(ConfigError, match="provider 与 model 必须成对"):
        studio.StudioService._call_model(
            OnlyGuard(), "prompt", model=None, provider=None, effort=None, what="生成证据"
        )


def test_unknown_task_is_rejected():
    svc = _svc(_task())
    svc._store_obj.peek = lambda task_id: {}
    with pytest.raises(Exception):
        svc.generate_evidence("nope")


# -- 已有正文：不调模型 ---------------------------------------------------


def test_supplied_body_skips_model_entirely():
    svc = _svc(_task())
    out = svc.generate_evidence("ho-ev-1", body=_CLEAN)
    assert out["ok"] is True
    assert out["generated"] is False
    assert svc.model_calls == []


def test_supplied_body_can_submit_without_model():
    svc = _svc(_task())
    out = svc.generate_evidence("ho-ev-1", body=_CLEAN, submit=True)
    assert out["submitted"] is True
    assert svc.model_calls == []
    assert svc.submitted == [out["body"]]
    assert out["submit"]["revision"] == 9


# -- 提交门槛 -------------------------------------------------------------


def test_submit_requires_deployed_status():
    svc = _svc(_task(status="verified"))
    with pytest.raises(ConflictError, match="只有 deployed"):
        svc.generate_evidence("ho-ev-1", body=_CLEAN, submit=True)
    assert svc.submitted == []


@pytest.mark.parametrize("submit", [True, False])
def test_stale_editor_attempt_is_refused_before_drafting_or_submitting(submit):
    svc = _svc(_task(attempt=4))
    with pytest.raises(ConflictError, match="共享报告轮次已变化（当前第 4 轮）"):
        svc.generate_evidence("ho-ev-1", attempt=3, body=_CLEAN if submit else None, submit=submit)
    assert svc.model_calls == []
    assert svc.submitted == []


def test_submit_then_deliver_when_asked():
    svc = _svc(_task())
    out = svc.generate_evidence("ho-ev-1", body=_CLEAN, submit=True, deliver_after=True)
    assert out["submitted"] is True
    assert out["deliver"] == {"result": "verified"}


def test_report_saved_even_when_deliver_cannot_start():
    svc = _svc(_task())

    def busy(_task_id):
        raise ConflictError("已有验收在进行")

    svc.deliver = busy
    out = svc.generate_evidence("ho-ev-1", attempt=3, body=_CLEAN, submit=True, deliver_after=True)
    assert out["submitted"] is True
    assert svc.submitted == [out["body"]]
    assert out["deliver"] is None
    assert out["deliver_error"] == "已有验收在进行"


def test_submit_does_not_deliver_by_default():
    svc = _svc(_task())
    out = svc.generate_evidence("ho-ev-1", body=_CLEAN, submit=True)
    assert out["deliver"] is None


# -- 违规正文：拒绝且不写交接仓 -------------------------------------------


def test_leaky_body_is_refused_and_not_submitted():
    leaky = "## 根因\nCookie: dropspot_saas_session=abc\n" + "x" * 300
    svc = _svc(_task())
    out = svc.generate_evidence("ho-ev-1", body=leaky, submit=True)
    assert out["ok"] is False
    assert "不得入库" in out["error"]
    assert svc.submitted == []


def test_short_body_is_refused_and_not_submitted():
    svc = _svc(_task())
    out = svc.generate_evidence("ho-ev-1", body="已通过", submit=True)
    assert out["ok"] is False
    assert svc.submitted == []


def test_model_output_with_leak_is_refused():
    svc = _svc(_task(), generated="## 根因\nBearer abcdefghijklmnopqrstuvwxyz012345\n" + "y" * 300)
    out = svc.generate_evidence("ho-ev-1")
    assert out["ok"] is False
    assert svc.submitted == []


# -- 选项 ----------------------------------------------------------------


def test_evidence_options_expose_models_and_efforts():
    svc = _svc(_task())

    class WithModels:
        _studio_state = staticmethod(
            lambda: {
                "provider": "p",
                "model": "m",
                "effort": "high",
                "models": [{"id": "m", "provider": "p", "reasoning": {"efforts": [{"id": "low"}, {"id": "high"}]}}],
            }
        )
        _efforts_for = studio.StudioService._efforts_for

    opts = studio.StudioService.evidence_options(WithModels())
    assert opts["executor"] == "dsh"
    assert opts["models"][0]["id"] == "m"
    assert opts["efforts"] == ["low", "high"]
    assert opts["selected_model"] == "m"
    assert opts["max_length"] == ev.MAX_LENGTH


# -- 问答式采集 -------------------------------------------------------------
#
# interview_evidence 与 generate_evidence 是两条路：后者假设数据已在手上，
# 前者假设数据不在手上、先出问题清单。这里钉住三件事：不写证据、只问缺的、
# 不需要业务证据的单子直接拒绝。

def _interview_svc(task, *, reply):
    """假服务：_call_model 返回给定的模型文本，不碰网络。"""

    class FakeService(studio.StudioService):
        def __init__(self):
            self._store_obj = _FakeStore(task)
            self.calls = []

        def _store(self, *, push=True):
            return self._store_obj

        def _evidence_rejection(self, task):
            return ""

        def _call_model(self, prompt, *, model, provider, effort, what):
            self.calls.append({"prompt": prompt, "what": what, "model": model})
            return reply, (model or "mod", provider or "prov", effort or "high")

    return FakeService()


def _evidence_task(**over):
    task = _task()
    task["require_business_evidence"] = True
    task.update(over)
    return task


def test_interview_returns_questions_not_a_draft():
    reply = "### 问题\n1. 问题：detail 的 status？ | 怎么取：复制响应\n"
    svc = _interview_svc(_evidence_task(), reply=reply)
    out = svc.interview_evidence("ho-ev-1", model="m", provider="p", effort="high")
    assert out["count"] == 1
    assert out["done"] is False
    assert out["questions"][0]["question"] == "detail 的 status？"
    # 关键：不产出证据正文
    assert "body" not in out
    assert svc.calls[0]["what"] == "生成问题清单"


def test_interview_says_done_when_nothing_missing():
    svc = _interview_svc(_evidence_task(), reply="### 问题\n无（数据已齐备）")
    out = svc.interview_evidence("ho-ev-1")
    assert out["done"] is True
    assert out["questions"] == []
    assert "已齐备" in out["message"]


def test_interview_requires_business_evidence():
    svc = _interview_svc(_task(require=False), reply="### 问题\n1. 问题：x | 怎么取：y")
    with pytest.raises(ConflictError, match="没有要求业务证据"):
        svc.interview_evidence("ho-ev-1")


def test_interview_feeds_previous_answers_back_into_prompt():
    svc = _interview_svc(_evidence_task(), reply="### 问题\n无（数据已齐备）")
    svc.interview_evidence(
        "ho-ev-1",
        qa=[{"question": "detail 的 status？", "answer": "pending"}],
    )
    prompt = svc.calls[0]["prompt"]
    assert "detail 的 status？" in prompt
    assert "pending" in prompt
    # 已经答过的不要重复问
    assert "已经覆盖的不要再问" in prompt


def test_interview_rejects_unknown_task():
    svc = _interview_svc(_evidence_task(), reply="### 问题\n无")
    svc._store_obj.peek = lambda task_id: {}
    with pytest.raises(Exception):
        svc.interview_evidence("nope")
