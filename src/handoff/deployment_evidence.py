"""Publish and reuse backend deployment ancestry observations via the shared task store."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from typing import Callable

from .config import Config, EnvConfig
from .deploy import CommitAncestry, VersionProbe, configured_probe_client, is_full_sha
from .errors import ConflictError, HandoffError
from .sanitize import clean
from .store import Actor, TaskStore
from .timeutil import iso

PENDING_DEPLOYMENT = frozenset({"merged", "delivered", "awaiting_merge"})
EVIDENCE_STATES = PENDING_DEPLOYMENT | {"deployed", "verified"}
EVENT_TYPE = "deployment.completed"


def deployment_target(task: dict) -> str | None:
    result = task.get("result") or {}
    # 交付结果优先，避免直接交付回填新 head_sha 后仍沿用旧部署快照。
    return result.get("merge_sha") or result.get("head_sha") or (task.get("deployment") or {}).get("target_sha")


def unmerged_pr(task: dict) -> bool:
    return task["status"] in {"delivered", "awaiting_merge"} and bool((task.get("result") or {}).get("pr_number"))


def delivery_identity(task: dict) -> tuple:
    return (task["id"], task["attempt"], task["target"]["repo"], task["acceptance"]["environment"], deployment_target(task))


def require_snapshot(task: dict, snapshot: dict) -> None:
    # TaskStore can retry a rejected push without the caller's expected_revision.
    if task["revision"] != snapshot["revision"]:
        raise ConflictError(f"{task['id']}: 部署探测后任务已更新，请重试", task_id=task["id"])


def evidence_fields(task: dict, env: EnvConfig, observed: str) -> dict:
    return {
        "proof": "deployment-ancestry-v1",
        "repo": task["target"]["repo"],
        "environment": env.name,
        "version_endpoint_sha256": hashlib.sha256((env.version_url() or "").encode()).hexdigest(),
        "target_sha": deployment_target(task),
        "observed_sha": observed,
    }


def has_deployment_evidence(store: TaskStore, task: dict, env: EnvConfig, observed: str) -> bool:
    if env.name != task["acceptance"]["environment"] or not env.version_url():
        return False
    if not is_full_sha(observed) or not is_full_sha(deployment_target(task)):
        return False
    return store.has_observation(task, EVENT_TYPE, evidence_fields(task, env, observed), actor_kind="worker")


def set_aligned_deployment(task: dict, env: EnvConfig, target_sha: str, observed_sha: str) -> None:
    task["deployment"].update(
        status="deployed", target_sha=target_sha, observed_sha=observed_sha,
        environment=env.name, url=env.url, updated_at=iso(), error=None,
    )


def refresh_deployment_evidence(
    store: TaskStore, config: Config, *, actor: Actor, log: Callable[[str], None],
) -> list[str]:
    """Probe each API once, and publish positive proofs without changing task status/checks.

    The handoff store is the trust boundary: the backend Git remote and its credentials
    never go into the evidence. A later frontend request must still live-probe the API.
    """
    tasks_by_environment = defaultdict(list)
    for task in store.list_tasks(status=list(EVIDENCE_STATES), sync=False):
        if task.get("conversation_origin"):
            continue
        try:
            _, _, repo_id, env_name, target = delivery_identity(task)
            repo = config.repositories.get(repo_id)
            env = config.environments.get(env_name)
            if not repo or repo.role != "backend" or not env or not env.version_url():
                continue
            if unmerged_pr(task) or not is_full_sha(target):
                continue
            tasks_by_environment[env].append((task, repo, target))
        except (KeyError, TypeError):
            # Old/malformed task data must not stop the other deployments from being checked.
            continue

    if not tasks_by_environment:
        return []
    probe = VersionProbe(configured_probe_client(config))
    ancestry_by_repo = {}
    published = []
    for env, tasks in tasks_by_environment.items():
        observed, error = probe.fetch(env)
        if error or not is_full_sha(observed):
            continue
        for task, repo, target in tasks:
            try:
                if has_deployment_evidence(store, task, env, observed):
                    continue
                if target != observed:
                    if repo.id not in ancestry_by_repo:
                        ancestry_by_repo[repo.id] = CommitAncestry(config.root, repo)
                    contains, _ = ancestry_by_repo[repo.id].contains(target, observed)
                    if not contains:
                        continue
                identity = delivery_identity(task)

                def still_current(current: dict) -> bool:
                    return (
                        current["status"] in EVIDENCE_STATES
                        and not unmerged_pr(current)
                        and delivery_identity(current) == identity
                    )

                if store.record_observation(
                    task["id"], event_type=EVENT_TYPE, summary=f"环境 {env.name} 的 {observed[:12]} 包含 {target[:12]}",
                    actor=actor, metadata=evidence_fields(task, env, observed), current=still_current,
                ):
                    published.append(task["id"])
            except HandoffError as exc:
                log(f"{task['id']}: 部署证据检查未完成：{clean(exc.message, 500)}")
    return published


def check_deployment_evidence(
    store: TaskStore,
    config: Config,
    request: dict,
    *,
    actor: Actor,
    log: Callable[[str], None],
) -> dict:
    """在后端按需核验提交图，并且只为后端实际观察到且确认包含的 SHA 发布证明。

    返回值是给前端的诊断结果，不是任务结论：included 只表示这次核验已经建立了
    可复用的部署证据；deliver 仍须在写入证明后重新读取并验证交付身份。
    """
    request_id = request.get("request_id")
    task_id = request.get("task_id")
    target = request.get("target_sha")
    requested_observed = request.get("observed_sha")

    def result(status: str, **extra) -> dict:
        return {
            "status": status,
            "request_id": request_id,
            "task_id": task_id,
            "target_sha": target,
            "observed_sha": requested_observed,
            **extra,
        }

    try:
        # 先刷到最新任务；共享 store 的 actor 是后端 worker，绝不使用前端的本地分支。
        store.sync()
    except HandoffError as exc:
        return result("store_error", reason=f"后端无法同步交接仓：{clean(exc.message, 500)}")
    if not isinstance(task_id, str):
        return result("invalid_request", reason="缺少 task_id")
    try:
        task = store.peek(task_id)
    except HandoffError as exc:
        return result("task_not_found", reason=f"后端交接仓没有该任务：{clean(exc.message, 300)}")
    if task.get("conversation_origin"):
        return result("not_applicable", reason="续聊交付只创建待审 PR，不推进部署")
    try:
        if task.get("status") not in EVIDENCE_STATES or unmerged_pr(task):
            return result("task_not_ready", reason=f"任务当前状态 {task.get('status')} 尚无部署目标")
        identity = delivery_identity(task)
        _, _, repo_id, env_name, actual_target = identity
        if not is_full_sha(target) or not is_full_sha(requested_observed):
            return result("invalid_request", reason="请求中的目标或环境提交不是完整 SHA")
        if actual_target != target:
            return result(
                "target_mismatch", actual_target=actual_target,
                reason=f"后端任务当前目标为 {actual_target or '空'}，不是请求中的 {target}",
            )
        repo = config.repositories.get(repo_id)
        env = config.environments.get(env_name)
        if not repo or repo.role != "backend" or not env or not env.version_url():
            return result("not_applicable", reason=f"后端配置无法探测目标仓库 {repo_id} / 环境 {env_name}")
    except (KeyError, TypeError) as exc:
        return result("not_applicable", reason=f"任务数据缺少部署身份: {type(exc).__name__}")

    try:
        observed, error = VersionProbe(configured_probe_client(config)).fetch(env)
    except HandoffError as exc:
        observed, error = None, exc.message
    if error or not is_full_sha(observed):
        return result(
            "probe_failed", observed_sha=observed if is_full_sha(observed) else None,
            reason=f"后端读取版本接口失败：{clean(str(error or '返回值不是完整 SHA'), 500)}",
        )
    if observed != requested_observed:
        return result(
            "observed_changed", observed_sha=observed,
            reason=f"环境版本在前后端探测之间已变化：前端读到 {requested_observed[:12]}，后端读到 {observed[:12]}",
        )

    if target != observed:
        try:
            contains, relation_error = CommitAncestry(config.root, repo).contains(target, observed)
        except HandoffError as exc:
            contains, relation_error = False, exc.message
        if relation_error:
            return result(
                "git_error", observed_sha=observed,
                reason=f"后端无法确认提交包含关系：{clean(str(relation_error), 500)}",
            )
        if not contains:
            return result(
                "not_included", observed_sha=observed, included=False,
                reason=f"后端提交图确认：环境提交 {observed} 不包含目标提交 {target}",
            )

    if has_deployment_evidence(store, task, env, observed):
        return result("included", observed_sha=observed, included=True, published=False, duplicate=True)

    def still_current(current: dict) -> bool:
        return (
            current["status"] in EVIDENCE_STATES
            and not unmerged_pr(current)
            and delivery_identity(current) == identity
        )

    try:
        published = store.record_observation(
            task["id"], event_type=EVENT_TYPE,
            summary=f"环境 {env.name} 的 {observed[:12]} 包含 {target[:12]}",
            actor=actor, metadata=evidence_fields(task, env, observed), current=still_current,
        )
    except HandoffError as exc:
        log(f"{task_id}: 部署证据发布未完成：{clean(exc.message, 500)}")
        return result(
            "evidence_publish_failed", observed_sha=observed, included=True, published=False,
            reason=f"后端已确认包含，但写入部署证明失败：{clean(exc.message, 500)}",
        )
    if published:
        return result("included", observed_sha=observed, included=True, published=True)

    # record_observation 返回 False 可能只是另一个进程刚好发布了同一证明。
    try:
        store.sync()
        current = store.peek(task_id)
        if still_current(current) and has_deployment_evidence(store, current, env, observed):
            return result("included", observed_sha=observed, included=True, published=False, duplicate=True)
    except HandoffError as exc:
        return result(
            "evidence_publish_failed", observed_sha=observed, included=True, published=False,
            reason=f"后端已确认包含，但重新同步部署证明失败：{clean(exc.message, 500)}",
        )
    return result(
        "stale_task", observed_sha=observed, included=True, published=False,
        reason="后端核验期间任务目标、尝试或状态发生变化，未发布旧身份的证据",
    )
