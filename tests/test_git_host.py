"""托管平台适配层：自动合并与直接合并的降级关系。

只测 `GitHubHost` 的调用序列，不真的调 `gh`：把 `_gh` 换成一个记录器，
断言「--auto 被拒之后会退回直接合并」，以及「两者都失败时把两段原因都说出来」。
"""

from __future__ import annotations

import pytest

from handoff.errors import ExecutionError
from handoff.git_host import GitHubHost, MergeRejected


class Recorder(GitHubHost):
    """把 _gh 换成记录器：按脚本决定哪次调用失败。"""

    def __init__(self, *, fail: set[str] | None = None):
        super().__init__()
        self.calls: list[list[str]] = []
        self.fail = fail or set()

    def _gh(self, args, *, input_text=None, check=True):
        self.calls.append(list(args))
        joined = " ".join(args)
        if any(marker in joined for marker in self.fail):
            if "--auto" in args:
                message = "Auto-merge is not allowed for this repository"
            else:
                message = "Base branch policy prohibits the merge"
            raise ExecutionError(f"gh {args[0]} {args[1]} 失败", stderr=f"GraphQL: {message}")
        return ""


def test_auto_merge_is_tried_first():
    """仓库支持 auto-merge 时只发一条命令，不做多余的一次直接合并。"""
    host = Recorder()
    host.enable_auto_merge("org/api", 7)
    assert host.calls == [["pr", "merge", "7", "--repo", "org/api", "--squash", "--auto"]]


def test_a_repo_without_auto_merge_falls_back_to_a_direct_merge():
    """`--auto` 被拒不代表 PR 合不了，只代表这条路不适用：退回立即合并。

    这是「上传代码后自动合并分支」真正靠得住的那一步——仓库没开 auto-merge 是
    常态，而 gate（MERGEABLE / CI 全绿 / 未命中高风险路径）已经在前一步把关。
    """
    host = Recorder(fail={"--auto"})
    host.enable_auto_merge("org/api", 7)
    assert host.calls == [
        ["pr", "merge", "7", "--repo", "org/api", "--squash", "--auto"],
        ["pr", "merge", "7", "--repo", "org/api", "--squash"],
    ]


def test_both_paths_failing_reports_both_reasons():
    """自动与直接合并都失败时，两段原因都要带出来，否则人只能看到一个笼统的失败。"""
    host = Recorder(fail={"pr merge"})
    with pytest.raises(MergeRejected) as exc:
        host.enable_auto_merge("org/api", 7)
    assert "自动合并与直接合并都失败" in exc.value.message


def test_merge_never_deletes_the_branch():
    """删分支是人的决定，交付链路不替人做。"""
    host = Recorder(fail={"--auto"})
    host.enable_auto_merge("org/api", 7)
    for call in host.calls:
        assert "--delete-branch" not in call


# --- gh 命令的重试机制 ---------------------------------------------------
#
# 不真的起 gh 子进程：把 git_host.run 与 executil.require 换成桩，观察
# 「调用了几次 / 退避算了多久 / 最终是成功还是抛错」。

from dataclasses import dataclass  # noqa: E402
import handoff.git_host as ghmod  # noqa: E402


@dataclass
class _Res:
    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0


class RunStub:
    """按脚本逐次返回 run() 结果，并记录每次 argv。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        index = min(len(self.calls) - 1, len(self.script) - 1)
        return self.script[index]


@pytest.fixture
def no_gh_binary(monkeypatch):
    monkeypatch.setattr(ghmod.executil, "require", lambda *a, **k: "gh")


def test_pr_view_retries_a_transient_failure_then_succeeds(monkeypatch, no_gh_binary):
    """`gh pr view` 遇到一次网络抖动后重试成功，不该把交付链判死。"""
    stub = RunStub([
        _Res(1, stderr="error: Connection reset by peer"),
        _Res(0, stdout='{"number": 7, "state": "OPEN", "url": "u", "statusCheckRollup": []}'),
    ])
    monkeypatch.setattr(ghmod, "run", stub)
    sleeps = []
    host = GitHubHost(retries=3, retry_backoff=0.5, sleep=sleeps.append)

    pr = host.get_pr("org/api", 7)

    assert pr.number == 7
    assert len(stub.calls) == 2, "第一次失败后应重试一次"
    assert sleeps == [0.5], "退避应按 base * 2**attempt 递增"


def test_pr_view_gives_up_after_retries(monkeypatch, no_gh_binary):
    """持续的网络失败重试到上限后抛错，消息里仍带着原始失败。"""
    stub = RunStub([_Res(1, stderr="connection timed out")])
    monkeypatch.setattr(ghmod, "run", stub)
    sleeps = []
    host = GitHubHost(retries=2, retry_backoff=0.25, sleep=sleeps.append)

    with pytest.raises(ExecutionError) as exc:
        host.get_pr("org/api", 7)

    assert "gh pr view 失败" in exc.value.message
    assert len(stub.calls) == 3, "初次 + 2 次重试"
    assert sleeps == [0.25, 0.5]


def test_deterministic_failure_is_not_retried(monkeypatch, no_gh_binary):
    """PR 不存在这类确定失败一次就抛，不浪费网络往返。"""
    stub = RunStub([_Res(1, stderr="could not find pull request")])
    monkeypatch.setattr(ghmod, "run", stub)
    sleeps = []
    host = GitHubHost(retries=3, sleep=sleeps.append)

    with pytest.raises(ExecutionError):
        host.get_pr("org/api", 999)

    assert len(stub.calls) == 1
    assert sleeps == []


def test_create_pr_is_never_retried(monkeypatch, no_gh_binary):
    """建 PR 有副作用：即便报网络错也不重试，避免重复建单。"""
    # create_pr 先 `pr create`，成功后才 `pr view`；这里让 create 直接失败。
    stub = RunStub([_Res(1, stderr="connection reset")])
    monkeypatch.setattr(ghmod, "run", stub)
    host = GitHubHost(retries=3)

    with pytest.raises(ExecutionError):
        host.create_pr("org/api", head="h", base="main", title="t", body="b")

    create_calls = [c for c in stub.calls if "create" in c]
    assert len(create_calls) == 1, "pr create 绝不能重试"


def test_ambiguous_auto_merge_failure_never_dispatches_direct_merge(monkeypatch, no_gh_binary):
    stub = RunStub([_Res(1, stderr="connection reset by peer")])
    monkeypatch.setattr(ghmod, "run", stub)
    with pytest.raises(ExecutionError) as exc:
        GitHubHost().enable_auto_merge("org/api", 7)
    assert not isinstance(exc.value, MergeRejected)
    assert len(stub.calls) == 1
    assert "--auto" in stub.calls[0]


def test_ambiguous_direct_merge_after_unsupported_auto_is_not_a_rejection(monkeypatch, no_gh_binary):
    stub = RunStub([
        _Res(1, stderr="GraphQL: Auto-merge is not allowed for this repository"),
        _Res(1, stderr="connection reset by peer"),
    ])
    monkeypatch.setattr(ghmod, "run", stub)
    with pytest.raises(ExecutionError) as exc:
        GitHubHost().enable_auto_merge("org/api", 7)
    assert not isinstance(exc.value, MergeRejected)
    assert len(stub.calls) == 2


def test_definite_policy_rejection_does_not_dispatch_direct_merge(monkeypatch, no_gh_binary):
    stub = RunStub([_Res(1, stderr="GraphQL: Base branch policy prohibits the merge")])
    monkeypatch.setattr(ghmod, "run", stub)
    with pytest.raises(MergeRejected):
        GitHubHost().enable_auto_merge("org/api", 7)
    assert len(stub.calls) == 1
