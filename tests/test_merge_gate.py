"""合并 gate：迁移分级与高风险路径不重复拦截。

背景：`backward_compatible` 是 task schema 的必填项，但 merge_gate 从来没读过它，
于是「可回滚的加列迁移」和「删列改类型」被同等对待，全被一条 migration 规则挡在
自动合并外——任务做完却要人再手点一次，正是这个死字段造成的。
"""

from __future__ import annotations

import pytest

from handoff.config import ChecksConfig, GateConfig
from handoff.git_host import PRState
from handoff.merge_gate import evaluate

SHA = "a" * 40

COMPATIBLE = {
    "required": True,
    "backward_compatible": True,
    "plan": "新增可空列，不回填历史",
    "rollback": "先回滚 API 读写，再删列",
    "manual_approval_required": False,
    "order": "before_deploy",
}


def _checks(**gate_kwargs) -> ChecksConfig:
    defaults = dict(
        high_risk_paths=("**/migrations/**", ".github/**"),
        deny_auto_merge_if_migration_required=False,
    )
    defaults.update(gate_kwargs)
    return ChecksConfig(gate=GateConfig(**defaults))


def _task(migration: dict, changed_paths: list[str]) -> dict:
    return {
        "status": "awaiting_merge",
        "migration": migration,
        "result": {"head_sha": SHA, "changed_paths": changed_paths},
    }


def _pr() -> PRState:
    return PRState(
        number=1,
        url="https://example.invalid/pr/1",
        state="OPEN",
        head_sha=SHA,
        mergeable="MERGEABLE",
        merge_state_status="CLEAN",
    )


def _decision(migration: dict, changed_paths: list[str], **gate_kwargs):
    return evaluate(_task(migration, changed_paths), _pr(), _checks(**gate_kwargs))


def test_backward_compatible_migration_allows_auto_merge():
    """向后兼容 + CI 会执行 → 放行。这是本次要修的「做完即可落地」。"""
    decision = _decision(COMPATIBLE, ["migrations/001_add_column.sql"])
    assert decision.ok, decision.reasons
    assert any("允许自动合并" in line for line in decision.passed)


@pytest.mark.parametrize(
    "overrides, expected",
    [
        ({"manual_approval_required": True}, "人工批准"),
        ({"backward_compatible": False}, "非向后兼容"),
        ({"order": "manual"}, "manual"),
    ],
)
def test_unsafe_migration_still_blocks(overrides, expected):
    """这三类必须继续留给人：声明要人看、回滚代价未知、没人执行迁移。"""
    decision = _decision({**COMPATIBLE, **overrides}, ["migrations/001_add_column.sql"])
    assert not decision.ok
    assert any(expected in reason for reason in decision.reasons), decision.reasons


def test_migration_change_without_declaration_blocks():
    """改了迁移文件却声明 required=false：没人执行迁移，必须拦。"""
    undeclared = {
        "required": False,
        "backward_compatible": True,
        "plan": "",
        "rollback": "",
        "manual_approval_required": False,
        "order": "manual",
    }
    decision = _decision(undeclared, ["migrations/001_add_column.sql"])
    assert not decision.ok
    assert any("migrations/" in reason for reason in decision.reasons)


def test_declared_migration_does_not_whitelist_other_high_risk_paths():
    """同一批改动里既改迁移又改 .github：迁移放行，但 .github 仍要拦。

    曾经只按整条命中串做子串匹配，会把这种混合批次整体误判成「已声明」。
    """
    decision = _decision(COMPATIBLE, ["migrations/001_add_column.sql", ".github/deploy.yml"])
    assert not decision.ok
    assert any(".github" in reason for reason in decision.reasons)
    assert not any("migrations/" in reason for reason in decision.reasons)


def test_high_risk_hit_blocks_by_default():
    """默认语义不变：命中高风险规则拦下自动合并，留给人。"""
    decision = _decision(
        {"required": False}, ["service/payment/bank_apply.go"], high_risk_paths=("**/payment/**",)
    )
    assert not decision.ok
    assert any("命中高风险规则" in reason for reason in decision.reasons)


def test_high_risk_hit_can_be_explicitly_allowed():
    """配置显式放行后命中不再拦，但必须留痕（写进通过说明）。"""
    decision = _decision(
        {"required": False},
        ["service/payment/bank_apply.go"],
        high_risk_paths=("**/payment/**",),
        allow_high_risk_auto_merge=True,
    )
    assert decision.ok, decision.reasons
    note = " ".join(decision.passed)
    assert "显式放行" in note
    assert "bank_apply.go" in note


def test_deny_switch_still_wins_when_configured():
    """显式打开 deny 开关时，兼容迁移也要拦——配置方的明确选择优先。"""
    decision = _decision(
        COMPATIBLE,
        ["migrations/001_add_column.sql"],
        deny_auto_merge_if_migration_required=True,
    )
    assert not decision.ok
    assert any("配置项" in reason for reason in decision.reasons)


def test_contradictory_manual_approval_is_called_out():
    """manual_approval_required=true 却声明 before_deploy，要明确指出自相矛盾。

    dropspot-api 的迁移挂在容器启动路径上（docker-entrypoint 每次启动跑
    `--migrate` → model.MigrateDB() → AutoMigrate）。既然自动执行，就不可能同时
    「等人批准」。这种矛盾多半是发单模板默认抄了 true，理由里要说清该改哪个字段，
    否则人只会反复问「任务做完了为什么不合并」。
    """
    decision = _decision(
        {**COMPATIBLE, "manual_approval_required": True},
        ["migrations/001_add_column.sql"],
    )
    assert not decision.ok
    reason = " ".join(decision.reasons)
    assert "矛盾" in reason
    assert "manual_approval_required" in reason
    assert "before_deploy" in reason


def test_manual_order_reports_no_startup_executor():
    """order=manual 时迁移不在启动路径上，拦下并说明原因。"""
    decision = _decision({**COMPATIBLE, "order": "manual"}, ["migrations/001_add_column.sql"])
    assert not decision.ok
    assert any("启动路径" in reason for reason in decision.reasons)
