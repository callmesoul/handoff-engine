"""PR 平台适配层。

Phase 0 决策：只做 GitHub（走 `gh`），不在核心逻辑里混写两套命令。
接 GitLab 时新增一个实现，接口不变。
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from . import executil
from .errors import ExecutionError
from .gitcmd import run
from .sanitize import clean
from .timeutil import iso


@dataclass
class CheckRun:
    name: str
    conclusion: str | None
    head_sha: str | None = None
    url: str | None = None

    @property
    def green(self) -> bool:
        return (self.conclusion or "").upper() in ("SUCCESS", "NEUTRAL", "SKIPPED")


@dataclass
class PRState:
    number: int
    url: str
    state: str  # OPEN | CLOSED | MERGED
    head_sha: str | None = None
    merge_commit_sha: str | None = None
    mergeable: str | None = None  # MERGEABLE | CONFLICTING | UNKNOWN
    merge_state_status: str | None = None
    checks: list[CheckRun] = field(default_factory=list)
    base_sha: str | None = None
    base_ref: str | None = None
    head_ref: str | None = None
    head_repo: str | None = None

    @property
    def merged(self) -> bool:
        return self.state.upper() == "MERGED" and bool(self.merge_commit_sha)


class MergeRejected(ExecutionError):
    """The platform definitively rejected this merge request (nothing enqueued)."""


class GitHost(Protocol):
    def create_pr(self, repo: str, *, head: str, base: str, title: str, body: str) -> PRState: ...
    def get_pr(self, repo: str, number: int) -> PRState: ...
    def enable_auto_merge(self, repo: str, number: int, *, method: str = "squash") -> None: ...
    def close_pr(self, repo: str, number: int) -> None: ...


#: `gh` 失败输出里「过一会儿再来就会好」的迹象。只对这类失败做重试，
#: 像 "PR not found" / "bad credentials" 这种确定的失败重试多少次都没用，
#: 只会把一次明确的失败拖成好几次无谓的网络往返。
_RETRYABLE_GH_MARKERS = (
    "could not resolve host",
    "connection refused",
    "connection reset",
    "connection timed out",
    "network is unreachable",
    "temporary failure",
    "timeout",
    "timed out",
    "rate limit",
    "secondary rate limit",
    "api rate limit exceeded",
    "server error",
    "internal server error",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "502",
    "503",
    "504",
    "429",
    "网络",
    "超时",
    "限流",
    "服务不可用",
)


def _gh_failure_is_retryable(res, stderr: str) -> bool:
    """`gh` 的某次失败值不值得退避重试。

    判据是「stderr 里有瞬时故障的迹象」，而不是错误类别：gh 的网络/服务端
    故障统一以非零退出码 + 一段人类可读文本返回，没有稳定的机器码。命中
    下面任一条才重试；否则一律当作确定性失败，立刻抛错。
    """
    text = f"{stderr} {getattr(res, 'stdout', '') or ''}".lower()
    return any(marker in text for marker in _RETRYABLE_GH_MARKERS)


_AUTO_MERGE_UNSUPPORTED = (
    "auto-merge is not allowed for this repository",
    "auto-merge is not allowed for this pull request",
)
_MERGE_REJECTIONS = _AUTO_MERGE_UNSUPPORTED + (
    "pull request is not mergeable",
    "base branch policy prohibits the merge",
    "protected branch hook declined",
    "repository rule violations found",
    "merge commits are not allowed on this repository",
    "squash merging is not allowed on this repository",
    "rebase merging is not allowed on this repository",
    "resource not accessible by personal access token",
    "resource not accessible by integration",
)


def _known_merge_response(exc: ExecutionError, markers: tuple[str, ...]) -> bool:
    text = f"{exc.message}\n{exc.context.get('stderr') or ''}".lower()
    # A broken connection or unknown output is NOT an acknowledgement.
    return not _gh_failure_is_retryable(None, text) and any(marker in text for marker in markers)


class GitHubHost:
    def __init__(
        self,
        binary: str = "gh",
        timeout: float = 60,
        *,
        retries: int = 3,
        retry_backoff: float = 0.5,
        sleep: Callable[[float], None] | None = None,
    ):
        self.binary = binary
        self.timeout = timeout
        # retries 是「额外」尝试次数，和 HttpClient 的语义一致。
        self.retries = max(0, int(retries))
        self.retry_backoff = max(0.0, float(retry_backoff))
        self._sleep = sleep or time.sleep
        self._resolved: str | None = None

    def binary_path(self) -> str:
        if self._resolved is None:
            self._resolved = executil.require(
                self.binary,
                env_var="HANDOFF_GH",
                hint="安装 GitHub CLI 并完成 gh auth login",
            )
        return self._resolved

    # 只读/幂等的 gh 子命令，网络抖动时可以安全重发；有副作用的命令
    # （pr create / pr merge / pr close）绝不自动重试，否则会重复建 PR 或
    # 重复触发合并。默认按「命令动词 + 资源」白名单判断，避免误伤。
    _RETRYABLE_SUBCOMMANDS = frozenset({
        ("pr", "view"),
        ("pr", "list"),
        ("pr", "checks"),
        ("pr", "status"),
        ("pr", "diff"),
        ("repo", "view"),
        ("api",),
    })

    @classmethod
    def _is_retryable_command(cls, args: list[str]) -> bool:
        if not args:
            return False
        if args[0] == "api":
            # `gh api` 可能是 GET 也可能是 POST；只有显式 GET（默认）才安全。
            return True
        return tuple(args[:2]) in cls._RETRYABLE_SUBCOMMANDS

    def _gh(self, args: list[str], *, input_text: str | None = None, check: bool = True, retry: bool | None = None) -> str:
        """执行一条 `gh` 命令，瞬时失败按指数退避重试。

        网络抖动、服务端 5xx、限流这类失败在交付链路里很常见（尤其 `gh pr
        view` 在合并 gate 里被反复调用），一次失败就断链太脆弱。这里只在
        stderr/stdout 命中瞬时故障迹象时重试，确定性失败不浪费往返次数。
        有副作用的命令（建 PR / 合并 / 关闭）不自动重试；`retry=True` 可强制开启。
        """
        if retry is None:
            retry = self._is_retryable_command(args)
        for attempt in range((self.retries + 1) if retry else 1):
            res = run(
                [self.binary_path(), *args],
                timeout=self.timeout,
                input_text=input_text,
                check_env=False,
            )
            if not check or res.ok:
                return res.stdout
            stderr = clean(res.stderr)
            if not retry or attempt == self.retries or not _gh_failure_is_retryable(res, stderr):
                raise ExecutionError(
                    f"gh {' '.join(args[:2])} 失败",
                    stderr=stderr,
                    code_text=res.returncode,
                )
            self._sleep(self.retry_backoff * (2 ** attempt))
        # pragma: no cover - 上面的循环必然返回或抛出
        raise ExecutionError(f"gh {' '.join(args[:2])} 失败")

    def create_pr(self, repo: str, *, head: str, base: str, title: str, body: str) -> PRState:
        out = self._gh(
            [
                "pr",
                "create",
                "--repo",
                repo,
                "--head",
                head,
                "--base",
                base,
                "--title",
                title,
                "--body-file",
                "-",
            ],
            input_text=body,
        )
        url = out.strip().splitlines()[-1].strip()
        match = re.search(r"/pull/(\d+)", url)
        if not match:
            raise ExecutionError(f"无法从 gh 输出解析 PR 编号: {clean(out, 200)}")
        return self.get_pr(repo, int(match.group(1)))

    def get_pr(self, repo: str, number: int) -> PRState:
        raw = self._gh(
            [
                "pr",
                "view",
                str(number),
                "--repo",
                repo,
                "--json",
                "number,url,state,headRefOid,headRefName,headRepository,headRepositoryOwner,baseRefOid,baseRefName,mergeCommit,mergeable,mergeStateStatus,statusCheckRollup",
            ]
        )
        data = json.loads(raw)
        merge_commit = data.get("mergeCommit") or {}
        checks = []
        for item in data.get("statusCheckRollup") or []:
            checks.append(
                CheckRun(
                    name=item.get("name") or item.get("context") or "<unknown>",
                    conclusion=item.get("conclusion") or item.get("state"),
                    head_sha=item.get("headOid") or data.get("headRefOid"),
                    url=item.get("targetUrl") or item.get("detailsUrl"),
                )
            )
        return PRState(
            number=int(data["number"]),
            url=data["url"],
            state=data.get("state", "OPEN"),
            head_sha=data.get("headRefOid"),
            merge_commit_sha=merge_commit.get("oid"),
            mergeable=data.get("mergeable"),
            merge_state_status=data.get("mergeStateStatus"),
            checks=checks,
            base_sha=data.get("baseRefOid"),
            base_ref=data.get("baseRefName"),
            head_ref=data.get("headRefName"),
            head_repo=(
                f"{data['headRepositoryOwner']['login']}/{data['headRepository']['name']}"
                if (data.get("headRepositoryOwner") or {}).get("login")
                and (data.get("headRepository") or {}).get("name") else None
            ),
        )

    def enable_auto_merge(self, repo: str, number: int, *, method: str = "squash") -> None:
        """开启「自动合并」。平台不支持时退回直接合并。

        `gh pr merge --auto` 只在仓库打开了 auto-merge、且有必需检查时才可用；
        没打开的仓库会直接报错（"Auto-merge is not allowed for this repository"）。
        那不是「合并失败」，而是「这条路不适用」——本意是「PR 可以合就合掉」，
        所以这里退成立即 squash 合并。真正的把关在前面：`merge_gate.evaluate`
        已经确认平台报告 MERGEABLE、必需 CI 全绿、没有命中高风险路径。
        """
        try:
            self._gh(["pr", "merge", str(number), "--repo", repo, f"--{method}", "--auto"])
            return
        except ExecutionError as auto_error:
            if not _known_merge_response(auto_error, _AUTO_MERGE_UNSUPPORTED):
                if _known_merge_response(auto_error, _MERGE_REJECTIONS):
                    detail = clean(auto_error.context.get("stderr") or auto_error.message, 500)
                    raise MergeRejected(f"PR #{number} 平台拒绝合并：{detail}") from auto_error
                raise
            try:
                # 不用 --delete-branch：删分支是人的决定，交付链路不替人做。
                self._gh(["pr", "merge", str(number), "--repo", repo, f"--{method}"])
            except ExecutionError as merge_error:
                kind = MergeRejected if _known_merge_response(merge_error, _MERGE_REJECTIONS) else ExecutionError
                auto_detail = clean(auto_error.context.get("stderr") or auto_error.message, 500)
                merge_detail = clean(merge_error.context.get("stderr") or merge_error.message, 500)
                raise kind(
                    f"PR #{number} 自动合并与直接合并都失败：{auto_detail}；{merge_detail}"
                ) from merge_error

    def close_pr(self, repo: str, number: int) -> None:
        self._gh(["pr", "close", str(number), "--repo", repo])


class NullHost:
    """没有平台凭据时的显式降级：创建 PR 直接失败，不静默假装成功。"""

    def create_pr(self, *args, **kwargs) -> PRState:  # noqa: D401
        raise ExecutionError("未配置 Git 托管凭据（gh），无法创建 PR")

    def get_pr(self, *args, **kwargs) -> PRState:
        raise ExecutionError("未配置 Git 托管凭据（gh），无法查询 PR")

    def enable_auto_merge(self, *args, **kwargs) -> None:
        raise MergeRejected("未配置 Git 托管凭据（gh），无法开启自动合并")

    def close_pr(self, *args, **kwargs) -> None:
        raise ExecutionError("未配置 Git 托管凭据（gh），无法关闭 PR")


class LocalHost:
    """沙箱专用：把 PR 记到本地文件，完全不联网。

    不模拟合并 —— enable_auto_merge 直接报错。没有真实平台，就不该产出 merge_sha。
    """

    def __init__(self, root: str | Path):
        self.dir = Path(root) / ".handoff-run" / "local-prs"

    def _repo_dir(self, repo: str) -> Path:
        return self.dir / repo.replace("/", "__")

    def _path(self, repo: str, number: int) -> Path:
        return self._repo_dir(repo) / f"pr-{number}.json"

    def create_pr(self, repo: str, *, head: str, base: str, title: str, body: str) -> PRState:
        directory = self._repo_dir(repo)
        directory.mkdir(parents=True, exist_ok=True)
        existing = sorted(directory.glob("pr-*.json"))
        number = max((int(p.stem.split("-")[1]) for p in existing), default=0) + 1
        payload = {
            "repo": repo,
            "number": number,
            "head": head,
            "base": base,
            "title": title,
            "body": body,
            "state": "OPEN",
            "created_at": iso(),
            "note": "本地沙箱记录，不是真实 PR",
        }
        self._path(repo, number).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return PRState(
            number=number,
            url=f"local://{repo}/pr/{number}",
            state="OPEN",
            mergeable="MERGEABLE",
        )

    def get_pr(self, repo: str, number: int) -> PRState:
        path = self._path(repo, number)
        if not path.is_file():
            raise ExecutionError(f"本地 PR 记录不存在: {path}")
        payload = json.loads(path.read_text(encoding="utf-8"))
        return PRState(
            number=number,
            url=f"local://{repo}/pr/{number}",
            state=payload.get("state", "OPEN"),
            mergeable="MERGEABLE",
        )

    def enable_auto_merge(self, repo: str, number: int, *, method: str = "squash") -> None:
        raise MergeRejected("本地沙箱不模拟合并：没有真实平台，就不会有 merge_sha")

    def close_pr(self, repo: str, number: int) -> None:
        path = self._path(repo, number)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["state"] = "CLOSED"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def get_host(name: str = "github", *, root: str | Path | None = None) -> GitHost:
    if name == "github":
        return GitHubHost()
    if name == "null":
        return NullHost()
    if name == "local":
        if root is None:
            raise ExecutionError("local 托管需要交接仓根目录")
        return LocalHost(root)
    raise ExecutionError(f"未支持的托管平台: {name}")
