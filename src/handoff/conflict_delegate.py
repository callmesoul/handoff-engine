"""PR 冲突回推原执行会话。

自动合并发现 PR 与目标分支冲突时，沙箱修复路径（conflict_resolution，需要显式
注入可信隔离执行器）通常不可用。这个模块把冲突修复委托给**产出这份代码的原
执行会话**：它最了解改动语义，而且会话还在（Studio/面板可 resume）。

回推通道按交付时登记的执行器选择：
- ``dsh``：``dsh-handoff-bridge`` 插件投递 prompt（result.executor_session_id）；
- ``codex``：本机 app-server 的 ``codex queue --thread``（result.codex_thread_id）；
- 其他执行器（zcode 子进程等）没有可回推通道，返回 skipped，留给人工。

去重：同一个 PR base（冲突来源）只回推一次；develop 又前进产生新冲突时
（base_sha 变化）才再次回推。会话推送修复后，worker 的合并推迟重试循环会
重新检测 mergeable 并自动完成合并。
"""

from __future__ import annotations

from typing import Callable

from .dsh_bridge import DshBridge
from .errors import HandoffError
from .gitcmd import run
from .sanitize import clean


def compose_conflict_message(
    task: dict,
    pr_number: int,
    pr_url: str,
    branch: str,
    base_ref: str,
) -> str:
    """给原执行会话的冲突修复指令。提交信息口径与引擎一致：不带任务号。"""
    result = task.get("result") or {}
    worktree = str(result.get("worktree") or "").strip()
    lines = [
        f"任务交付的 PR #{pr_number}（{pr_url or '链接缺失'}）与 {base_ref} 有合并冲突，"
        "请在原工作区修复并推送，推送成功后引擎会自动完成合并与部署验收：",
        f"- 工作区：{worktree or '（登记里没有 worktree 路径，请按分支自行定位）'}（分支 {branch}）",
        f"- 步骤：git fetch origin，然后 git merge origin/{base_ref}；"
        "只做保守冲突解决，保留本次任务的改动语义，不要顺手修改无关代码。",
        "- 生成文件（如 docs/openapi.json）按「两侧新增都保留」处理；"
        "解决后编译并运行与改动相关的测试。",
        "- 提交合并结果后 git push 到原分支；提交信息只描述解决了什么冲突，"
        "不要包含任务号或任务标题。",
        "- 不需要重做实现，也不要改动任务单；推送完成即结束。",
    ]
    return "\n".join(lines)


def conflict_delegate_target(task: dict) -> tuple[str | None, str | None]:
    """返回 (executor, 会话标识)；没有可回推的会话时返回 (None, None)。"""
    result = task.get("result") or {}
    executor = str(result.get("executor") or "").strip().lower()
    if executor == "dsh":
        session = str(result.get("executor_session_id") or "").strip()
        return (executor, session) if session.startswith("session-") else (None, None)
    if executor == "codex":
        thread = str(result.get("codex_thread_id") or "").strip()
        return (executor, thread) if thread else (None, None)
    return (None, None)


def send_conflict_delegate(
    *,
    task: dict,
    pr_number: int,
    pr,
    config,
    executor: str,
    session: str,
    runner_host=None,
) -> None:
    """把冲突修复指令投递给原执行会话。失败抛 HandoffError。"""
    result = task.get("result") or {}
    branch = str(result.get("branch") or "")
    base_ref = getattr(pr, "base_ref", None) or task["target"]["base_ref"]
    message = compose_conflict_message(
        task, pr_number, getattr(pr, "url", "") or "", branch, base_ref
    )
    if executor == "dsh":
        bridge = DshBridge.from_config(
            url=config.notifications.dsh_bridge_url,
            token_env=config.notifications.dsh_bridge_token_env,
        )
        bridge.post(
            session,
            message,
            request_id=f"merge-conflict-{task['id']}-{getattr(pr, 'base_sha', '') or 'unknown'}",
        )
        return
    # codex：本机 app-server 的 codex queue
    codex = _require_codex()
    outcome = run(
        [codex, "queue", "--thread", session, "--message", message],
        timeout=60,
        check_env=False,
    )
    if not outcome.ok:
        raise HandoffError(
            "codex queue 推送失败（会话可能不在本机 app-server 上，或已结束）",
            stderr=clean(outcome.stderr, 400),
        )


def _require_codex() -> str:
    from .executil import require

    return require("codex", env_var="HANDOFF_CODEX")


__all__ = [
    "compose_conflict_message",
    "conflict_delegate_target",
    "send_conflict_delegate",
]
