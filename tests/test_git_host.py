"""托管平台适配层：自动合并与直接合并的降级关系。

只测 `GitHubHost` 的调用序列，不真的调 `gh`：把 `_gh` 换成一个记录器，
断言「--auto 被拒之后会退回直接合并」，以及「两者都失败时把两段原因都说出来」。
"""

from __future__ import annotations

import pytest

from handoff.errors import ExecutionError
from handoff.git_host import GitHubHost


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
            raise ExecutionError(f"gh {args[0]} {args[1]} 失败")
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
    with pytest.raises(ExecutionError) as exc:
        host.enable_auto_merge("org/api", 7)
    assert "自动合并与直接合并都失败" in exc.value.message


def test_merge_never_deletes_the_branch():
    """删分支是人的决定，交付链路不替人做。"""
    host = Recorder(fail={"--auto"})
    host.enable_auto_merge("org/api", 7)
    for call in host.calls:
        assert "--delete-branch" not in call
