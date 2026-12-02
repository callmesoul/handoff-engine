import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from handoff.conflict_resolution import ResolutionError, TestRule as Rule, resolve_conflicts
from handoff.config import GateConfig


def git(path, *args):
    return subprocess.run(['git', *args], cwd=path, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).stdout.strip()


@pytest.fixture
def setup_repo(tmp_path):
    remote = tmp_path / 'remote.git'
    local = tmp_path / 'local'
    subprocess.run(['git', 'init', '--bare', str(remote)], check=True, capture_output=True)
    subprocess.run(['git', 'init', str(local)], check=True, capture_output=True)
    git(local, 'config', 'user.name', 'test')
    git(local, 'config', 'user.email', 'test@example.test')
    (local / 'a.txt').write_text('original\n')
    git(local, 'add', '.')
    git(local, 'commit', '-m', 'initial')
    git(local, 'branch', '-M', 'main')
    git(local, 'remote', 'add', 'origin', str(remote))
    git(local, 'push', 'origin', 'main')
    git(local, 'checkout', '-b', 'feature')
    (local / 'a.txt').write_text('feature\n')
    git(local, 'commit', '-am', 'feature')
    head = git(local, 'rev-parse', 'HEAD')
    git(local, 'push', 'origin', 'feature')
    git(local, 'checkout', 'main')
    (local / 'a.txt').write_text('base\n')
    git(local, 'commit', '-am', 'base')
    base = git(local, 'rev-parse', 'HEAD')
    git(local, 'push', 'origin', 'main')
    # This unrelated dirty file must never be touched.
    (local / 'dirty.txt').write_text('keep')
    return remote, local, head, base


def arguments(setup_repo):
    remote, local, head, base = setup_repo
    task = {'id': 'task-1', 'scope': {'allowed_paths': ['a.txt'], 'forbidden_paths': []}, 'target': {'repo': 'r'}}
    def runner(_runner, wt, prompt, **kwargs):
        assert 'feature' not in prompt or prompt
        (wt / 'a.txt').write_text('resolved\n')
        return SimpleNamespace(status='completed', result={'status': 'completed'})
    return dict(task=task, repo=SimpleNamespace(remote_url=str(remote)), store=SimpleNamespace(list_tasks=lambda: []),
                runner=object(), root=local, head_sha=head, base_sha=base,
                head_ref='refs/heads/feature', base_ref='refs/heads/main',
                tests=(Rule(('a.txt',), (sys.executable, '-c', "from pathlib import Path; assert Path('a.txt').read_text().strip() == 'resolved'")),),
                verify_pr=lambda *args: True, before_push=lambda *args: True,
                sandbox_runner=runner, gate=GateConfig())


def test_real_merge_and_fast_forward(setup_repo):
    args = arguments(setup_repo)
    result = resolve_conflicts(**args)
    remote, local, head, base = setup_repo
    assert git(remote, 'rev-parse', 'refs/heads/feature') == result.commit_sha
    assert git(remote, 'rev-list', '--parents', '-n', '1', result.commit_sha).split() == [result.commit_sha, head, base]
    assert git(remote, 'show', result.commit_sha + ':a.txt') == 'resolved'
    assert (local / 'dirty.txt').read_text() == 'keep'


def test_unknown_tests_never_push(setup_repo):
    args = arguments(setup_repo)
    args['tests'] = (Rule(('other',), ('git', 'status')),)
    with pytest.raises(ResolutionError, match='no trusted test'):
        resolve_conflicts(**args)
    assert git(setup_repo[0], 'rev-parse', 'refs/heads/feature') == setup_repo[2]


def test_failing_tests_never_push(setup_repo):
    args = arguments(setup_repo)
    args['tests'] = (Rule(('a.txt',), ('git', 'diff', '--exit-code', 'HEAD~1', 'HEAD')),)
    with pytest.raises(ResolutionError, match='test failed'):
        resolve_conflicts(**args)
    assert git(setup_repo[0], 'rev-parse', 'refs/heads/feature') == setup_repo[2]


def test_rejects_changed_remote_before_work(setup_repo):
    args = arguments(setup_repo)
    args['head_sha'] = '0' * 40
    with pytest.raises(ResolutionError, match='remote head/base changed'):
        resolve_conflicts(**args)


def test_failed_runner_never_pushes(setup_repo):
    args = arguments(setup_repo)
    args['sandbox_runner'] = lambda *args, **kwargs: SimpleNamespace(status='completed', result={'status': 'failed'})
    with pytest.raises(ResolutionError, match='runner did not complete'):
        resolve_conflicts(**args)
    assert git(setup_repo[0], 'rev-parse', 'refs/heads/feature') == setup_repo[2]


def test_post_push_record_failure_requires_reconciliation(setup_repo):
    args = arguments(setup_repo)
    args['after_push'] = lambda *args: False
    with pytest.raises(ResolutionError, match='push succeeded but recording failed'):
        resolve_conflicts(**args)
    assert git(setup_repo[0], 'rev-parse', 'refs/heads/feature') != setup_repo[2]


def test_runner_cannot_change_index(setup_repo):
    args = arguments(setup_repo)
    def bad_runner(runner, wt, prompt, **kwargs):
        (wt / 'a.txt').write_text('resolved\n')
        git(wt, 'add', 'a.txt')
        return SimpleNamespace(status='completed', result={'status': 'completed'})
    args['sandbox_runner'] = bad_runner
    with pytest.raises(ResolutionError, match='merge state'):
        resolve_conflicts(**args)
    assert git(setup_repo[0], 'rev-parse', 'refs/heads/feature') == setup_repo[2]


def test_ref_moves_during_cas(setup_repo):
    args = arguments(setup_repo)
    def move(*_):
        git(setup_repo[1], 'push', '--force', 'origin', 'main:feature')
        return True
    args['before_push'] = move
    with pytest.raises(ResolutionError, match='remote head/base changed'):
        resolve_conflicts(**args)
    assert git(setup_repo[0], 'rev-parse', 'refs/heads/feature') == setup_repo[3]


def test_test_workdir_must_not_escape(setup_repo):
    args = arguments(setup_repo)
    args['tests'] = (Rule(('a.txt',), ('git', 'status'), cwd='..'),)
    with pytest.raises(ResolutionError, match='outside worktree'):
        resolve_conflicts(**args)
    assert git(setup_repo[0], 'rev-parse', 'refs/heads/feature') == setup_repo[2]


def test_cas_rejection_never_pushes(setup_repo):
    args = arguments(setup_repo)
    args['before_push'] = lambda *args: False
    with pytest.raises(ResolutionError, match='CAS rejected'):
        resolve_conflicts(**args)
    assert git(setup_repo[0], 'rev-parse', 'refs/heads/feature') == setup_repo[2]
