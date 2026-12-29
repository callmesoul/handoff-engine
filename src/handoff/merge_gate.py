"""合并 gate。

自动合并只对低风险任务开放。任一条不满足就留给人。
注意：`gh pr merge --auto` 成功只代表「已开启自动合并」，不代表已合并。
必须继续轮询，直到平台明确返回 MERGED，并读到完整 merge commit OID。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable

from .config import ChecksConfig
from .errors import ExecutionError
from .git_host import PRState
from .pathgate import high_risk_hits


@dataclass
class GateDecision:
    ok: bool
    reasons: list[str] = field(default_factory=list)
    passed: list[str] = field(default_factory=list)
    high_risk_overrides: tuple[str, ...] = ()


def _manual_approval_reason(migration: dict) -> str:
    """任务单要求人工批准迁移时的说明。

    `manual_approval_required=true` 与 `order=before_deploy/after_deploy` 是
    互相矛盾的声明：后者说明迁移挂在部署启动路径上（dropspot-api 的
    docker-entrypoint 每次启动都跑 `--migrate` → model.MigrateDB()），既已自动
    执行就不可能同时「等人批准」。这种矛盾多半来自发单模板默认抄了 true，而不是
    真有人要审批——所以理由里直接点出来，让发单方改字段，而不是每次都来问
    「为什么任务做完了不合并」。
    """
    order = migration.get("order")
    if order in ("before_deploy", "after_deploy"):
        return (
            "任务单要求人工批准迁移（manual_approval_required=true），但它又声明"
            f" order={order} 由部署启动流程自动执行——两者矛盾。若迁移确实由 "
            "--migrate 自动完成，应把 manual_approval_required 改为 false"
        )
    return "迁移要求人工批准"


def _is_declared_migration_hit(hit: str, migration_declared: bool) -> bool:
    """这条高风险命中是不是「任务单已经声明过的迁移改动」。

    `high_risk_hits` 返回的是 `"<path> 命中高风险规则 <pattern>"`：路径和命中
    的规则都在里面。只有**路径本身**落在 migrations 目录下、且任务单明确声明了
    迁移（required=true）时才算预期内。必须只看路径——否则同一批改动里既改了
    `.github/**` 又改了 migrations 时，整条会被误判成已声明而放行。
    """
    if not migration_declared:
        return False
    path = hit.split(" 命中高风险规则 ", 1)[0].strip().replace("\\", "/")
    return "migrations/" in path


def evaluate(task: dict, pr: PRState, checks: ChecksConfig) -> GateDecision:
    reasons: list[str] = []
    passed: list[str] = []
    gate = checks.gate
    result = task["result"]

    if task["status"] != "awaiting_merge":
        reasons.append(f"任务状态是 {task['status']}，不是 awaiting_merge")
    else:
        passed.append("任务处于 awaiting_merge")

    if pr.state.upper() != "OPEN":
        reasons.append(f"PR 状态是 {pr.state}，不是 OPEN")
    else:
        passed.append("PR 处于 OPEN")

    if pr.head_sha and result.get("head_sha") and pr.head_sha != result["head_sha"]:
        reasons.append(f"PR head {pr.head_sha[:12]} 与任务单记录 {result['head_sha'][:12]} 不一致")
    else:
        passed.append("PR head SHA 与任务单一致")

    if gate.required_checks:
        missing = []
        red = []
        for required in gate.required_checks:
            matched = [c for c in pr.checks if required.lower() in c.name.lower()]
            if not matched:
                missing.append(required)
                continue
            for check in matched:
                if check.head_sha and result.get("head_sha") and check.head_sha != result["head_sha"]:
                    red.append(f"{check.name} 的检查结果属于 {check.head_sha[:12]}，不是当前 head")
                elif not check.green:
                    red.append(f"{check.name} 结论是 {check.conclusion}")
        if missing:
            reasons.append(f"缺少必需的 CI 检查: {', '.join(missing)}")
        if red:
            reasons.extend(red)
        if not missing and not red:
            passed.append("必需 CI 检查全绿且对应当前 head")

    if (pr.mergeable or "").upper() != "MERGEABLE":
        reasons.append(f"平台报告 PR 不可自动合并（mergeable={pr.mergeable}, state={pr.merge_state_status}）")
    else:
        passed.append("平台报告可合并")

    migration = task.get("migration") or {}
    migration_declared = bool(migration.get("required"))
    if migration_declared:
        # `backward_compatible` 是 schema 必填项，但这里曾完全没有读它：结果是
        # 「可回滚的加列迁移」和「删列/改类型」被同等对待，全被 migration 一条
        # 规则挡在自动合并外。任务做完却不能自动落地、人要再手点一次，正是这个
        # 死字段造成的。
        #
        # 判定依据是「迁移由谁执行」，不是「有没有迁移」：
        #
        # dropspot-api 的迁移实际由容器入口在每次启动时自动跑完——
        #   docker-entrypoint.sh: `player-app --migrate` → main.go → model.MigrateDB()
        #   → AutoMigrate(MigrateModels...)
        # 所以只要目标模型已经登记在 MigrateModels 里、且列变更是向后兼容的，
        # 合并进 develop 触发部署时迁移就跟着完成了，不需要人先手动执行。
        # `migrations/*.sql` 只是同一次变更的手工备份，没有任何进程消费它
        # （grep 全仓只有测试在 os.ReadFile 它）。
        #
        # 于是分级为：
        #   人工批准                                → 留给人（任务单明说要人看）
        #   非向后兼容                              → 留给人（回滚代价未知）
        #   order=manual（迁移不在启动路径上）      → 留给人（部署完没东西执行它）
        #   向后兼容 + before/after_deploy          → 放行，部署时由 --migrate 执行
        if migration.get("manual_approval_required"):
            reasons.append(_manual_approval_reason(migration))
        elif not migration.get("backward_compatible", True):
            reasons.append("迁移声明为非向后兼容，自动合并关闭")
        elif (migration.get("order") or "manual") == "manual":
            reasons.append("迁移执行位置是 manual，不在部署启动路径上，自动合并关闭")
        elif gate.deny_auto_merge_if_migration_required:
            reasons.append("任务需要数据库迁移，自动合并关闭（配置项）")
        else:
            passed.append(
                f"迁移向后兼容且由部署启动流程（--migrate，{migration.get('order')}）执行，允许自动合并"
            )
    # 高风险路径是兜底网，不该和上面已经判过的迁移规则重复罚一次：任务如果把
    # migration 声明清楚（required/兼容性/执行位置都写了），命中 migrations/**
    # 就是预期内的，不额外拦。真正要拦的是「改了迁移文件却声明不需要迁移」——
    # 那时候没人执行迁移，硬合并等于把库结构留在半截。
    risky = high_risk_hits(result.get("changed_paths") or [], list(gate.high_risk_paths))
    unexpected = [
        hit for hit in risky if not _is_declared_migration_hit(hit, migration_declared)
    ]
    overrides = tuple(unexpected) if gate.allow_high_risk_auto_merge is True else ()
    if overrides:
        # 配置显式放行：命中仍要留痕（通过说明里写清命中了什么），但不拦。
        passed.append(
            "高风险命中已由 gate.allow_high_risk_auto_merge 显式放行："
            + "；".join(overrides)
        )
    elif unexpected:
        reasons.extend(unexpected)
    elif risky:
        passed.append("迁移文件改动已由任务单声明，不重复拦截")
    if not risky:
        passed.append("改动路径未命中高风险规则")

    return GateDecision(ok=not reasons, reasons=reasons, passed=passed, high_risk_overrides=overrides)


def wait_for_merge(
    host,
    repo: str,
    pr_number: int,
    *,
    timeout_seconds: float = 1800,
    interval_seconds: float = 15,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    logger: Callable[[str], None] | None = None,
) -> PRState:
    """轮询直到 MERGED。超时仍 open/queued 时返回最后一次状态，调用方不得写 merged。"""
    started = clock()
    last = host.get_pr(repo, pr_number)
    while True:
        if last.merged:
            return last
        if last.state.upper() in ("CLOSED",):
            return last
        if clock() - started >= timeout_seconds:
            if logger:
                logger(f"等待 PR #{pr_number} 合并超时（状态 {last.state}）")
            return last
        if logger:
            logger(f"PR #{pr_number} 状态 {last.state}，继续等待合并")
        sleep(interval_seconds)
        last = host.get_pr(repo, pr_number)


def assert_merged(pr: PRState) -> str:
    if not pr.merged or not pr.merge_commit_sha:
        raise ExecutionError(f"PR 尚未合并（state={pr.state}），不能写 merged")
    return pr.merge_commit_sha
