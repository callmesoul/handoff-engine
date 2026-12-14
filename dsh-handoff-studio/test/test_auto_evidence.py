"""自动补证据的判据测试。

这一层最容易出的错不是「写不出来」，而是**在没拿到数据时也写了一份看起来
像证据的东西**——那正是引擎那门槛当初要拦的。所以这里的第一组测试钉的都是
「不该动的时候一动不动」：

  1. 会话失效 / 404 / 没有 data → 绝不提交，且原因说人话
  2. 有真实观测（哪怕 checks 全 fail）→ 该提交
  3. 正文只由事实块组成时仍然通过引擎的观测判据
  4. 模型分析及上一轮报告不能替代本轮事实
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ENGINE_DIR = Path(__file__).resolve().parents[1] / "engine"
ENGINE_SRC = Path(__file__).resolve().parents[1].parent / "src"
for extra in (str(ENGINE_SRC), str(ENGINE_DIR)):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from handoff import acceptance_report as engine_report  # noqa: E402
from handoff_studio import auto_evidence as ae  # noqa: E402
from handoff_studio import dev_probe  # noqa: E402


def _task(**over):
    task = {
        "id": "ho-auto-1",
        "title": "部分到账显示已付清",
        "status": "deployed",
        "attempt": 4,
        "require_business_evidence": True,
        "requirement": "核对 paymentId=86 的详情与列表。",
        "target": {"repo": "acme/api", "base_ref": "develop"},
        "deployment": {
            "url": "https://api.example.dev",
            "target_sha": "a" * 40,
            "observed_sha": "b" * 40,
        },
        "acceptance": {"report": "必须有实测", "checks": []},
        "result": {"verification_outcome": ae.AWAITING},
    }
    task.update(over)
    return task


def _detail_probe(**over):
    """一份「真的取到数据」的探测结果（形状与 dev_probe.probe 一致）。"""
    probe = {
        "ok": False,
        "base": "https://api.example.dev",
        "api": {"base": "https://api.example.dev/api/v1", "tried": []},
        "version": {"http": 200, "sha": "c" * 40},
        "detail": {
            "http": 200,
            "data": {
                "paymentId": 86,
                "status": "paid",
                "coverage": {
                    "state": "PARTIAL",
                    "amountDue": 189,
                    "confirmedBankAmount": 1,
                    "appliedWalletAmount": 0,
                    "remainingAmount": 188,
                    "currency": "XCG",
                },
                "allowedActions": [],
                "orderCode": "24495365",
                "proofAccessUrl": "https://storage.example/x?X-Goog-Signature=deadbeef",
                "bankReceipts": [
                    {
                        "amount": 1,
                        "currency": "XCG",
                        "disposition": "partial",
                        "status": "applied",
                        "source": "TEST-BANK",
                        "reference": "24495365",
                    }
                ],
            },
        },
        "lists": {
            "pending": {"http": 200, "count": 0, "rows": []},
            "paid": {
                "http": 200,
                "count": 1,
                "rows": [{"paymentId": 86, "status": "paid", "coverage": {"state": "PARTIAL"}}],
            },
        },
        "checks": {
            "detail_status_pending": "fail",
            "coverage_partial": "pass",
            "paid_list_absent": "fail",
        },
        "auth_failed": False,
    }
    probe.update(over)
    return probe


# -- 决策：不该动的时候一动不动 --------------------------------------------


@pytest.mark.parametrize(
    "probe, reason_hint",
    [
        ({"auth_failed": True, "detail": {"http": 401}, "checks": {}}, "会话"),
        ({"detail": {"http": 404}, "checks": {}}, "404"),
        ({"detail": {"http": None, "error": "timeout"}, "checks": {}}, "探测"),
        ({"detail": {"http": 200, "data": None}, "checks": {}}, "详情"),
        (None, "尚未探测"),
    ],
)
def test_no_real_observation_means_no_submission(probe, reason_hint):
    out = ae.decide(_task(), probe)
    assert out["action"] == "idle"
    assert reason_hint in out["reason"]
    # 关键：observation() 也必须拒绝，不能一边说 idle 一边给出数据
    assert ae.observation(probe or {}) is None


def test_observation_absent_but_details_deny_session():
    probe = _detail_probe()
    probe["auth_failed"] = True
    assert ae.observation(probe) is None


def test_verified_without_auto_accept_is_left_alone():
    out = ae.decide(_task(status="verified"), _detail_probe())
    assert out["action"] == "idle"
    assert "前端验收" in out["reason"]


def test_verified_with_auto_accept_proceeds():
    report = {"source": "submitted", "attempt": 4, "body": "预期 HTTP 403。实际 HTTP 403。"}
    out = ae.decide(_task(status="verified", result={"report": report}), _detail_probe(), auto_accept=True)
    assert out["action"] == "accept"


def test_old_verified_from_only_version_is_not_auto_accepted():
    report = {"source": "submitted", "attempt": 4, "body": "observed_sha: " + "b" * 40}
    out = ae.decide(_task(status="verified", result={"report": report}), _detail_probe(), auto_accept=True)
    assert out["action"] == "idle"
    assert "需要重验" in out["reason"]


def test_named_contract_cannot_be_satisfied_by_generic_automatic_probe():
    task = _task(acceptance={"evidence_scenarios": {"denied": {"expected": 403}}})
    assert ae.decide(task, _detail_probe())["action"] == "idle"


def test_task_without_evidence_requirement_is_skipped():
    out = ae.decide(_task(require_business_evidence=False), _detail_probe())
    assert out["action"] == "idle"


def test_deployed_without_awaiting_outcome_is_skipped():
    task = _task()
    task["result"] = {}
    out = ae.decide(task, _detail_probe())
    assert out["action"] == "idle"


def test_real_observation_triggers_evidence():
    out = ae.decide(_task(), _detail_probe())
    assert out["action"] == "evidence"


# -- 观测裁剪：不把签名 URL / 客户身份带进证据 ----------------------------


def test_observation_drops_signed_urls_and_identity():
    obs = ae.observation(_detail_probe())
    blob = json.dumps(obs, ensure_ascii=False)
    assert "X-Goog-Signature" not in blob
    assert "proofAccessUrl" not in blob
    # 判定需要的字段必须保留
    assert obs["detail"]["status"] == "paid"
    assert obs["detail"]["coverage"]["state"] == "PARTIAL"
    assert obs["detail"]["coverage"]["remainingAmount"] == 188


def test_observation_keeps_only_whitelisted_receipt_fields():
    obs = ae.observation(_detail_probe())
    receipt = obs["detail"]["bankReceipts"][0]
    assert set(receipt) <= {"amount", "currency", "disposition", "status", "source", "reference"}


# -- 正文组装：仍然能过引擎的观测判据 -------------------------------------


def test_facts_only_body_passes_engine_evidence_gate():
    obs = ae.observation(_detail_probe())
    body = ae.compose(_task(), obs, None)
    # 引擎放行判据：不能自称拿不到，且必须有真实观测字段
    assert engine_report.has_environment_evidence(body) is True


def test_facts_only_body_contains_measured_values():
    obs = ae.observation(_detail_probe())
    body = ae.compose(_task(), obs, None)
    assert "PARTIAL" in body
    assert "188" in body
    assert "paymentId" in body


def test_advisory_prose_cannot_add_or_override_observed_facts():
    actual_body = ae.compose(_task(), ae.observation(_detail_probe()), "## 根因\n尚未执行另一场景")
    assert engine_report.has_environment_evidence(actual_body)
    metadata_only = ae.compose(_task(), {"observed_sha": "a" * 40}, "实际：42")
    assert not engine_report.has_environment_evidence(metadata_only)


def test_facts_only_body_passes_engine_gate_even_with_bad_previous_report():
    """旧版本曾把自动摘要标为已提交；不能再次把它带入报告。"""
    task = _task()
    task["result"]["report"] = {
        "attempt": 5,
        "source": "submitted",
        "body": (
            "# 共享验收报告（attempt 5，验收流程自动生成）\n"
            "- reject-declaration-requires-auth：passed\n"
            "    - POST .../declarations/reject → HTTP 401（期望 401）\n"
            "## 未验证项\n未能取得 dev 真实观测，走查不了。\n"
        ),
    }
    obs = ae.observation(_detail_probe())
    body = ae.compose(task, obs, None)
    # 被拒的旧正文绝不能出现在新证据里
    assert "上一轮分析" not in body
    assert "HTTP 401" not in body
    assert "走查不了" not in body
    # 而且新正文必须能过引擎的放行判据
    assert engine_report.has_environment_evidence(body) is True


def test_gap_claim_in_engine_summary_is_not_reused():
    """引擎自动摘要不复用，即使 401 是预期的检查结果。"""
    task = _task()
    task["result"]["report"] = {
        "attempt": 5,
        "source": "engine",
        "body": (
            "# 共享验收报告（attempt 5，验收流程自动生成）\n"
            "- reject-declaration-requires-auth：passed（severity=blocking）\n"
            "    - POST https://api.dev/.../reject → HTTP 401（期望 401）\n"
            "## 结论\n以本任务 result.checks 为准。\n"
        ),
    }
    obs = ae.observation(_detail_probe())
    body = ae.compose(task, obs, None)
    assert "HTTP 401" not in body
    assert "验收流程自动生成" not in body
    assert engine_report.has_environment_evidence(body) is True


def test_good_previous_report_is_still_preserved():
    """上一轮分析本身能过门禁时仍然保留，不白白丢掉有用的分析。"""
    task = _task()
    task["result"]["report"] = {
        "attempt": 5,
        "source": "submitted",
        "body": "## 根因\n详情 status=pending，coverage=PARTIAL，remainingAmount=188。\n",
    }
    obs = ae.observation(_detail_probe())
    body = ae.compose(task, obs, None)
    assert "上一轮分析" in body
    assert "> 详情 status=pending" in body
    metadata_only = ae.compose(task, {"observed_sha": "a" * 40}, None)
    assert not engine_report.has_environment_evidence(metadata_only)
    assert engine_report.has_environment_evidence(body) is True


def test_engine_summary_is_not_reused_even_when_it_mentions_observations():
    task = _task()
    task["result"]["report"] = {"source": "engine", "attempt": 4, "body": "实际：42"}
    body = ae.compose(task, {"observed_sha": "a" * 40}, None)
    assert "实际：42" not in body
    assert not engine_report.has_environment_evidence(body)


# -- paymentId 从需求里取，不写死 -----------------------------------------


def test_payment_id_read_from_requirement():
    task = _task(requirement="核对 paymentId=86 的详情。")
    assert ae.payment_id_from(task) == 86


def test_payment_id_absent_returns_default_not_guess():
    task = _task(requirement="核对某张单的详情。")
    assert ae.payment_id_from(task) is None
    assert ae.payment_id_from(task, 7) == 7


# -- 探测器前缀：/v1 必须解析到 /api/v1（即 base=/api） ------------------


def test_api_bases_tries_api_first():
    """`/v1/...` 挂在 `/api` 下，所以 base 的第一候选必须是 `/api`。

    写成 `/api/v1` 会拼出 `/api/v1/v1/...`——一次必然的 404，实测确认过。
    """
    assert dev_probe._api_bases("https://api.example.dev")[0] == "https://api.example.dev/api"


def test_api_bases_does_not_double_prefix():
    bases = dev_probe._api_bases("https://api.example.dev/api")
    assert bases == ["https://api.example.dev/api"]


def test_api_bases_unwraps_a_full_business_url():
    """有人把部署地址填成整条业务地址时，别拼成 /api/v1/v1/...。"""
    bases = dev_probe._api_bases("https://api.example.dev/api/v1")
    assert bases[0] == "https://api.example.dev/api"
    assert not any("/api/v1/" in base for base in bases)


def test_api_bases_includes_root_as_last_resort():
    bases = dev_probe._api_bases("https://api.example.dev")
    assert bases[-1] == "https://api.example.dev"


class _Client:
    """假 HTTP 客户端：只有 `working_prefix` 下的业务路径才返回 200。"""

    def __init__(self, working_prefix: str, detail_data: dict | None = None):
        self.working_prefix = working_prefix
        self.detail_data = detail_data or {"paymentId": 86, "status": "paid"}
        self.calls: list[str] = []

    def request(self, method, url, headers=None, body=None):
        self.calls.append(url)

        class _Resp:
            def __init__(self, status, payload):
                self.status = status
                self.body = json.dumps(payload)

        if url.endswith("/version"):
            return _Resp(200, {"sha": "c" * 40})
        if not url.startswith(self.working_prefix + "/v1/"):
            return _Resp(404, {"code": 404, "message": "Cannot POST " + url})
        if "/detail" in url:
            return _Resp(200, {"code": 0, "data": self.detail_data})
        return _Resp(200, {"code": 0, "data": {"list": []}})


def test_probe_discovers_api_prefix(monkeypatch, tmp_path):
    monkeypatch.setattr(
        dev_probe, "read_cookie", lambda root: "dropspot_admin_session=abc"
    )
    client = _Client("https://api.example.dev/api")

    import handoff.http_client as http_client

    monkeypatch.setattr(http_client, "HttpClient", lambda **kwargs: client)

    out = dev_probe.probe(tmp_path, "https://api.example.dev", payment_id=86)
    assert out["api"]["base"] == "https://api.example.dev/api"
    assert out["detail"]["http"] == 200
    # 第一个业务请求就是对的：不该先浪费一次 404
    business = [url for url in client.calls if "/payment/review/" in url]
    assert business[0].endswith("/api/v1/payment/review/detail")
    assert len(out["api"]["tried"]) == 1


def test_probe_reports_error_when_every_prefix_404(monkeypatch, tmp_path):
    monkeypatch.setattr(
        dev_probe, "read_cookie", lambda root: "dropspot_admin_session=abc"
    )
    client = _Client("https://nowhere.invalid/other")

    import handoff.http_client as http_client

    monkeypatch.setattr(http_client, "HttpClient", lambda **kwargs: client)

    out = dev_probe.probe(tmp_path, "https://api.example.dev", payment_id=86)
    assert out["detail"]["http"] == 404
    assert "404" in out["error"]
    # 关键：这不是「会话失效」，别把原因说错
    assert out["auth_failed"] is False
    assert ae.observation(out) is None
