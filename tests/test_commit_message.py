"""提交信息规范化：只讲本仓库改动，不带交接仓的任务单叙事。

回归样本取自真实提交 598ce67——那次把任务 ID、acceptance 字段、dry-run 过程
全抄进了提交信息正文。
"""

from handoff.commit_message import MAX_SUBJECT, compose, fallback, normalize

#: 真实坏样本的正文形态（保留结构，任务 ID 用测试里常见的那条）。
REAL_BAD = """feat(studio): 需求驱动的只读接口探测，补齐全自动证据的最后一块

任务 ho-20261211-01M9HZ2EGG2M2ERKH66SY9ZY1D 又卡在「自动检查通过、待补证据」。
它的 acceptance.checks 只有 version（契约明确说不算业务证据），而真正的业务只读
接口 POST /api/v1/payment/review/orders/list、/orders/detail 只写在 requirement 里。
上一轮的通用通道（从已通过的 HTTP 检查取数）因此拿不到业务观测，自动线程永远 idle。

## 新增通道

`auto_evidence.interfaces_from_requirement()` 从需求正文提取显式声明的只读接口，
`StudioService._probe_requirement_endpoints()` 用本地会话去 dev 实际调用，
把真实响应（递归脱敏后）作为观测交给自动补证据链路。

安全约束（缺一不可）：
- 只认相对路径 `/api/...` 或 `/v1/...`，绝不从需求里取外部 URL；
- 路径命中写语义（apply/reject/pay/cancel/...）直接丢弃，只保留 list/detail/query；
- 响应递归丢掉 url/signature/token/email/phone/name/company 等字段后才进事实块；
- 最多 6 个接口、同 (method,path) 去重；401/空响应不算观测。

取数顺序：专用 payment 探测器 → 需求只读接口 → 已通过的验收 HTTP 检查；
三者都没有就如实判 idle，一次都不提交。

## 验证

- test_auto_evidence_endpoints.py 新增 11 个用例。
- 用真实卡单 dry-run：list 返回 200 + 真实数据，事实块通过引擎观测门禁。
- 该任务本身已推进到 verified；引擎已重启加载新代码。
"""


def test_real_bad_message_drops_all_store_narrative():
    message = normalize(REAL_BAD)
    assert message
    assert "ho-202611" not in message
    assert "任务单" not in message and "卡单" not in message
    assert "acceptance" not in message
    assert "idle" not in message
    assert "引擎已重启" not in message
    # markdown 标题不进提交信息
    assert "##" not in message


def test_real_bad_message_keeps_the_technical_core():
    message = normalize(REAL_BAD)
    assert message.splitlines()[0] == "feat(studio): 需求驱动的只读接口探测，补齐全自动证据的最后一块"
    # 安全约束那段讲的是本仓库实现，属于该保留的内容
    assert "/api/..." in message
    assert "401" in message


def test_plain_conventional_subject_survives():
    assert normalize("feat: 订单接口新增 status 字段") == "feat: 订单接口新增 status 字段"


def test_scoped_subject_with_body_survives():
    raw = (
        "fix(gitignore): 修复被编码损坏的中文注释\n\n"
        "`.trash/` 与 `.codex/current-editor-context.json` 两条规则\n"
        "被吞进注释行尾导致失效。"
    )
    message = normalize(raw)
    assert message.startswith("fix(gitignore): 修复被编码损坏的中文注释")
    assert ".trash/" in message


def test_engine_metadata_lines_are_stripped():
    raw = (
        "feat: 自动补证据并重跑验收\n\n"
        "task: ho-20261211-01M9HZ2EGG2M2ERKH66SY9ZY1D\n"
        "attempt: 2\n"
        "codex-run: run-abc123\n\n"
        "新增需求只读接口探测器。"
    )
    message = normalize(raw)
    assert "ho-202611" not in message
    assert "attempt" not in message and "codex-run" not in message
    assert "新增需求只读接口探测器。" in message


def test_pure_store_narrative_yields_nothing():
    """整条信息都在讲任务单：清洗后为空，交给兜底，而不是拼出残句。"""
    raw = (
        "任务 ho-20261211-01M9HZ2EGG2M2ERKH66SY9ZY1D 又卡在「待补证据」。\n\n"
        "## 验证\n"
        "- 该任务已推进到 verified。"
    )
    assert normalize(raw) == ""


def test_empty_input_yields_nothing():
    assert normalize("") == ""
    assert normalize(None) == ""
    assert normalize("   \n\n  ") == ""


def test_subject_is_truncated_to_limit():
    raw = "feat: " + "很长的标题" * 40
    message = normalize(raw)
    assert len(message.splitlines()[0]) <= MAX_SUBJECT


def test_fallback_lists_changed_paths_without_task_id():
    message = fallback("接口增加状态字段", ["src/a.java", "src/b.java"], executor="zcode")
    assert message.splitlines()[0] == "zcode: 接口增加状态字段"
    assert "- src/a.java" in message and "- src/b.java" in message
    assert "ho-" not in message


def test_fallback_caps_long_path_lists():
    paths = [f"src/f{i}.java" for i in range(30)]
    message = fallback("批量改动", paths)
    assert "另有 18 个文件" in message


def test_compose_prefers_clean_executor_message():
    message = compose("feat: 新增探测器", "任务标题", ["src/x.py"], executor="zcode")
    assert message == "feat: 新增探测器"


def test_compose_falls_back_when_executor_message_is_noise():
    raw = "任务 ho-20261211-01M9HZ2EGG2M2ERKH66SY9ZY1D 又卡在待补证据。"
    message = compose(raw, "接口增加状态字段", ["src/orders/Status.java"], executor="zcode")
    assert message.splitlines()[0] == "zcode: 接口增加状态字段"
    assert "ho-" not in message
    assert "- src/orders/Status.java" in message


def test_message_about_the_rules_itself_survives():
    """本模块自己的提交信息也要能活下来。

    判据踩过的坑：一开始按词表删「任务单」「任务 ID」，结果讨论提交信息规范的
    提交被自己删掉了大半。判据只能锚在具体任务实例上（卡单、待补证据、该任务…），
    不能锚在话题词上。
    """
    raw = (
        "fix(worker): 提交信息只讲本仓库改动\n\n"
        "执行器把任务单正文整段抄进了提交信息（任务 ID、acceptance 字段、dry-run 过程）。\n"
    )
    message = normalize(raw)
    assert message.startswith("fix(worker): 提交信息只讲本仓库改动")
    assert "执行器把任务单正文整段抄进了提交信息" in message


def test_compose_never_emits_task_id_from_summary():
    message = compose(
        None,
        "任务标题",
        ["src/x.py"],
        summary="任务 ho-20261211-01M9HZ2EGG2M2ERKH66SY9ZY1D 已完成",
        executor="zcode",
    )
    assert "ho-" not in message
