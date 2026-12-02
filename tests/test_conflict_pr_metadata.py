"""PR metadata used to bind a conflict repair to its exact refs."""
import json

from handoff.git_host import GitHubHost


class FakeHost(GitHubHost):
    def _gh(self, args, **kwargs):
        self.args = args
        return json.dumps({
            "number": 2, "url": "https://github.com/org/repo/pull/2", "state": "OPEN",
            "headRefOid": "a" * 40, "baseRefOid": "b" * 40,
            "headRefName": "dsh/task/attempt-1", "baseRefName": "main",
            "headRepositoryOwner": {"login": "org"}, "headRepository": {"name": "repo"},
            "mergeable": "CONFLICTING", "statusCheckRollup": [],
        })


def test_conflict_pr_identity_is_reported():
    host = FakeHost()
    pr = host.get_pr("org/repo", 2)
    assert (pr.head_sha, pr.base_sha, pr.head_ref, pr.base_ref, pr.head_repo) == (
        "a" * 40, "b" * 40, "dsh/task/attempt-1", "main", "org/repo"
    )
    assert "baseRefOid" in host.args[-1]
