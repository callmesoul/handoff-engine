"""部署对齐。

版本接口至少返回 {"sha": "<full sha>"}。比较用完整 SHA，不比较前七位。
超时不写进 SHA 字段，写 deployment.status。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .config import Config, EnvConfig, PollConfig, RepoConfig
from .errors import ExecutionError, GitError
from .gitcmd import git
from .http_client import HttpClient
from .sanitize import clean

_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_SHA_KEYS = ("sha", "commit", "commit_sha", "git_sha", "revision", "version")

#: 提交图缓存是可再生的本地副本：取不到时先退避重试，结构性损坏时重建，
#: 不要求人工删目录（历史故障：上次 clone 被中断留下非空目录，git clone
#: 从此永远报「destination path already exists」，每次验收都卡在同一句
#: 「无法读取仓库 ... 的提交图」）。网络与凭据问题不重建——它们重试也不会
#: 自愈，原样带着 stderr 上报，由人处理。
_CACHE_RETRIES = 3
_CACHE_RETRY_SLEEP = 1.0
_TRANSIENT_GIT_MARKERS = (
    "cannot lock ref",
    "index.lock",
    "unable to create",
    "another git process",
    "could not read from remote",
    "could not resolve host",
    "connection timed out",
    "connection reset",
    "early eof",
    "remote end hung up",
    "operation timed out",
    "temporary failure in name resolution",
)
_STRUCTURAL_GIT_MARKERS = (
    "does not appear to be a git repository",
    "not a git repository",
    "bad object",
    "corrupt",
    "invalid object",
    "unable to read tree",
)


def is_full_sha(value: object) -> bool:
    return isinstance(value, str) and _SHA_RE.fullmatch(value) is not None


def configured_probe_client(config: Config) -> HttpClient:
    return HttpClient(
        timeout=config.deploy_poll.request_timeout_seconds,
        deny_cidrs=config.checks.verifier.deny_cidrs,
        allow_private=getattr(config, "allow_private_http", False),
    )


@dataclass
class DeploymentResult:
    status: str  # deployed | timeout | failed
    observed_sha: str | None
    attempts: int
    error: str | None = None


def _has_marker(result, markers: tuple[str, ...]) -> bool:
    text = f"{getattr(result, 'stderr', '') or ''}{getattr(result, 'stdout', '') or ''}".lower()
    return any(marker in text for marker in markers)


def _git_retry(cwd: str | Path, *args: str, timeout: float = 120):
    """瞬时失败（并发抢锁、网络抖动）退避重试，其余原样返回。"""
    result = None
    for attempt in range(_CACHE_RETRIES):
        result = git(cwd, *args, timeout=timeout)
        if result.ok or not _has_marker(result, _TRANSIENT_GIT_MARKERS):
            return result
        if attempt + 1 < _CACHE_RETRIES:
            time.sleep(_CACHE_RETRY_SLEEP * (attempt + 1))
    return result


def _unreadable_message(repo: RepoConfig, cache: Path) -> str:
    return (
        f"无法读取仓库 {repo.id} 的提交图（remote={repo.remote_url}，缓存={cache}）："
        "确认本机对该远端有只读访问（SSH key / 网络 / 代理）后重试；"
        "缓存目录若是上次 clone 中断留下的残骸，删除后重试会自动重建"
    )


class CommitAncestry:
    """用 Git 提交图判断 observed 是否包含 target。

    SHA 本身没有可比较的先后顺序；只有 target 是 observed 的祖先时，才能
    证明共享 dev 已经部署了目标改动。优先复用 worker 的仓库缓存，避免重复
    clone；前端机没有缓存时会建立只读 bare 缓存。

    缓存只是本地副本：缺失、不完整或结构性损坏时自动重建，不把「本机缓存
    坏了」永久报成部署证据读取失败；网络与凭据问题仍如实上报。
    """

    def __init__(self, root: str | Path, repo: RepoConfig):
        self.root = Path(root)
        self.repo = repo
        self.cache = repo.cache_path(self.root)
        self._refreshed = False

    def contains(self, target_sha: str, observed_sha: str) -> tuple[bool, str | None]:
        if target_sha == observed_sha:
            return True, None
        try:
            self._ensure_cache()
            self._ensure_commit(target_sha)
            self._ensure_commit(observed_sha)
        except (ExecutionError, GitError) as exc:
            return False, exc.message

        result = git(self.cache, "merge-base", "--is-ancestor", target_sha, observed_sha, timeout=60)
        if result.returncode == 0:
            return True, None
        if result.returncode == 1:
            return False, None
        return False, f"无法比较部署提交关系: {clean(result.stderr, 500)}"

    def _present(self) -> bool:
        """缓存目录在不在（bare 看 HEAD，普通 clone 看 .git）。"""
        return (self.cache / ".git").exists() or (self.cache / "HEAD").is_file()

    def _ensure_cache(self) -> None:
        if not self._present():
            self._rebuild()
            self._refreshed = True
            return
        if self._refreshed:
            return
        ref = self.repo.pr_base_ref or self.repo.default_branch
        result = _git_retry(
            self.cache,
            "fetch",
            "--no-tags",
            "origin",
            f"+refs/heads/{ref}:refs/remotes/origin/{ref}",
            timeout=300,
        )
        if result.ok:
            self._refreshed = True
            return
        if _has_marker(result, _STRUCTURAL_GIT_MARKERS):
            # 目录在但已经不是可用的仓库（引用/对象被写坏、origin 被改错）：
            # 重建一次再取，而不是让每个任务都卡在同一个坏缓存上。
            self._rebuild()
            self._refreshed = True
            return
        raise ExecutionError(_unreadable_message(self.repo, self.cache), stderr=clean(result.stderr, 500))

    def _rebuild(self) -> None:
        """重建缓存。旧目录改名留档，不直接删（它同时是 worker worktree 的仓库宿主）。"""
        self._set_aside()
        try:
            self.cache.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            # 父目录建不出来（权限/沙箱拒绝）不是 git 失败，但也必须变成
            # 结构化错误，而不是让 deliver 带着 traceback 崩掉。
            raise ExecutionError(
                _unreadable_message(self.repo, self.cache),
                stderr=clean(str(exc), 500),
            ) from exc
        result = None
        for attempt in range(_CACHE_RETRIES):
            result = git(
                self.root,
                "clone",
                "--bare",
                "--filter=blob:none",
                "--no-tags",
                "--quiet",
                self.repo.remote_url,
                str(self.cache),
                timeout=900,
            )
            if result.ok:
                return
            if not _has_marker(result, _TRANSIENT_GIT_MARKERS):
                break
            # 上一次尝试可能已经建了半个目录；不清掉的话 git 会以
            # 「destination path already exists」直接失败，重试就永远过不去。
            self._set_aside()
            if attempt + 1 < _CACHE_RETRIES:
                time.sleep(_CACHE_RETRY_SLEEP * (attempt + 1))
        raise ExecutionError(
            _unreadable_message(self.repo, self.cache),
            stderr=clean(result.stderr if result else "", 500),
        )

    def _set_aside(self) -> None:
        if not self.cache.exists() and not self.cache.is_symlink():
            return
        base = f"{self.cache.name}.unreadable-{int(time.time())}"
        aside = self.cache.with_name(base)
        suffix = 1
        while aside.exists():
            aside = self.cache.with_name(f"{base}-{suffix}")
            suffix += 1
        try:
            self.cache.rename(aside)
        except OSError as exc:
            raise ExecutionError(
                f"无法重建仓库 {self.repo.id} 的提交图缓存：{self.cache} 改不了名",
                stderr=clean(str(exc), 500),
            ) from exc

    def _ensure_commit(self, sha: str) -> None:
        if git(self.cache, "cat-file", "-e", f"{sha}^{{commit}}", timeout=30).ok:
            return
        result = _git_retry(self.cache, "fetch", "--no-tags", "origin", sha, timeout=300)
        if not result.ok or not git(self.cache, "cat-file", "-e", f"{sha}^{{commit}}", timeout=30).ok:
            raise ExecutionError(
                f"仓库 {self.repo.id} 中找不到部署提交 {sha[:12]}",
                stderr=clean(result.stderr, 500),
            )


class VersionProbe:
    def __init__(self, client: HttpClient | None = None):
        self.client = client or HttpClient()

    def fetch(self, env: EnvConfig) -> tuple[str | None, str | None]:
        url = env.version_url()
        if not url:
            return None, f"环境 {env.name} 未配置 url，无法确认部署版本"
        try:
            resp = self.client.request("GET", url, headers={"Accept": "application/json"})
        except ExecutionError as exc:
            return None, exc.message
        if resp.status >= 400:
            return None, f"{url} 返回 HTTP {resp.status}"
        try:
            payload = resp.json()
        except ValueError:
            return None, f"{url} 返回的不是 JSON"
        if not isinstance(payload, dict):
            return None, f"{url} 返回的 JSON 不是对象"
        for key in _SHA_KEYS:
            value = payload.get(key)
            if isinstance(value, str) and is_full_sha(value.strip()):
                return value.strip(), None
        return None, f"{url} 未返回可识别的完整 SHA（接受字段：{', '.join(_SHA_KEYS)}）"


def wait_for_deployment(
    env: EnvConfig,
    target_sha: str,
    poll: PollConfig,
    *,
    probe: VersionProbe | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    logger: Callable[[str], None] | None = None,
    contains: Callable[[str, str], tuple[bool, str | None]] | None = None,
) -> DeploymentResult:
    probe = probe or VersionProbe()
    started = clock()
    interval = max(1.0, poll.interval_seconds)
    attempts = 0
    last_error: str | None = None
    observed: str | None = None

    while True:
        attempts += 1
        observed, error = probe.fetch(env)
        if error:
            last_error = error
            if logger:
                logger(f"版本接口未就绪: {error}")
        elif observed:
            deployed = observed == target_sha
            relation_error = None
            if not deployed and contains is not None:
                deployed, relation_error = contains(target_sha, observed)
            if deployed:
                return DeploymentResult("deployed", observed, attempts)
            if relation_error:
                last_error = f"无法确认 {observed[:12]} 是否包含目标 {target_sha[:12]}: {relation_error}"
            else:
                last_error = f"版本接口当前是 {observed[:12]}，尚未包含目标 {target_sha[:12]}"
            if logger:
                logger(last_error)

        elapsed = clock() - started
        if elapsed + interval > poll.timeout_seconds:
            return DeploymentResult("timeout", observed, attempts, clean(last_error, 500))
        sleep(interval)
        interval = min(interval * max(1.0, poll.backoff_factor), poll.max_interval_seconds)
