from handoff.config import RepoConfig
from handoff.deploy import CommitAncestry
from helpers import git, make_bare_remote


def _remote_with_two_commits(tmp_path):
    """bare 远端：v1 是 v2 的祖先，返回 (bare, 旧 sha, 新 sha)。"""
    remote = make_bare_remote(tmp_path, "api", {"api.txt": "v1\n"})
    seed = tmp_path / "api-seed"
    target = git(seed, "rev-parse", "HEAD")
    (seed / "api.txt").write_text("v2\n", encoding="utf-8")
    git(seed, "add", "api.txt")
    git(seed, "commit", "-m", "newer dev")
    observed = git(seed, "rev-parse", "HEAD")
    git(seed, "push", "origin", "dev:dev")
    return remote, target, observed


def _repo(remote, cache_dir=".handoff-run/repo-cache/org__api") -> RepoConfig:
    return RepoConfig(
        id="org/api",
        role="backend",
        host="local",
        default_branch="main",
        allowed_base_refs=("dev",),
        pr_base_ref="dev",
        cache_dir=cache_dir,
        remote=str(remote),
    )


def test_commit_ancestry_uses_git_graph(tmp_path):
    remote = make_bare_remote(tmp_path, "api", {"api.txt": "v1\n"})
    seed = tmp_path / "api-seed"
    target = git(seed, "rev-parse", "HEAD")
    (seed / "api.txt").write_text("v2\n", encoding="utf-8")
    git(seed, "add", "api.txt")
    git(seed, "commit", "-m", "newer dev")
    observed = git(seed, "rev-parse", "HEAD")
    git(seed, "push", "origin", "dev:dev")

    root = tmp_path / "handoff"
    root.mkdir()
    repo = RepoConfig(
        id="org/api",
        role="backend",
        host="local",
        default_branch="main",
        allowed_base_refs=("dev",),
        pr_base_ref="dev",
        cache_dir=".handoff-run/repo-cache/org__api",
        remote=str(remote),
    )
    ancestry = CommitAncestry(root, repo)

    assert ancestry.contains(target, observed) == (True, None)
    assert ancestry.contains(observed, target) == (False, None)


def test_commit_ancestry_rebuilds_interrupted_cache(tmp_path):
    """上次 clone 被中断留下的非空目录，不能让提交图永远读不到。"""
    remote, target, observed = _remote_with_two_commits(tmp_path)
    root = tmp_path / "handoff"
    root.mkdir()
    repo = _repo(remote)
    cache = repo.cache_path(root)
    (cache / "objects").mkdir(parents=True)
    (cache / "objects" / "leftover").write_text("interrupted clone", encoding="utf-8")

    ancestry = CommitAncestry(root, repo)

    assert ancestry.contains(target, observed) == (True, None)
    # 坏目录留档而不是直接删掉，方便人工排查
    assert [p.name for p in cache.parent.iterdir() if ".unreadable-" in p.name]
    assert ancestry.contains(observed, target) == (False, None)


def test_commit_ancestry_rebuilds_when_cache_origin_is_gone(tmp_path):
    """缓存里的 origin 被改坏是结构性损坏：重建后继续用，不让人手动删目录。"""
    remote, target, observed = _remote_with_two_commits(tmp_path)
    root = tmp_path / "handoff"
    root.mkdir()
    repo = _repo(remote)
    assert CommitAncestry(root, repo).contains(target, observed) == (True, None)
    git(repo.cache_path(root), "remote", "remove", "origin")

    assert CommitAncestry(root, repo).contains(target, observed) == (True, None)


def test_commit_ancestry_reports_unreachable_remote(tmp_path):
    """网络/凭据问题不当成缓存损坏静默重建，而是带着可操作提示上报。"""
    root = tmp_path / "handoff"
    root.mkdir()
    repo = _repo(tmp_path / "missing.git")

    ok, message = CommitAncestry(root, repo).contains("a" * 40, "b" * 40)

    assert ok is False
    assert message and "无法读取仓库 org/api 的提交图" in message
    assert "只读访问" in message
