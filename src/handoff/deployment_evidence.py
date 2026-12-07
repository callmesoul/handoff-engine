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
