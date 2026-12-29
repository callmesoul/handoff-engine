"""Worker's conflict path fails closed and records the new head."""
from types import SimpleNamespace

from handoff.config import ChecksConfig
from handoff.git_host import PRState
from handoff.worker import Worker, WorkerOptions


class Store:
    def __init__(self, task):
        self.task = task
    def get(self, _):
        import copy
        return copy.deepcopy(self.task)
    def record_observation(self, task_id, *, current, event_type, **kwargs):
        assert task_id == self.task['id'] and current(self.task)
        assert event_type == 'merge.blocked'
        return True
    def update(self, _, *, expected_revision, mutate, **kwargs):
        assert expected_revision == self.task['revision']
        mutate(self.task)
        self.task['revision'] += 1


class Host:
    def __init__(self, pr):
        self.pr = pr
    def get_pr(self, *args):
        return self.pr


def setup():
    head, base = 'a' * 40, 'b' * 40
    task = {'id': 'task', 'revision': 1, 'status': 'awaiting_merge',
            'target': {'base_ref': 'main', 'repo': 'org/api'},
            'result': {'branch': 'agent/task', 'head_sha': head, 'pr_number': 1,
                       'changed_paths': ['src/x.py'], 'checks': []}}
    pr = PRState(number=1, url='url', state='OPEN', head_sha=head, base_sha=base,
                 head_ref='agent/task', base_ref='main', head_repo='org/api', mergeable='CONFLICTING')
    repo = SimpleNamespace(id='org/api', pr_base_ref='main')
    worker = Worker.__new__(Worker)
    worker.options = WorkerOptions(worker_id='test')
    worker.store, worker.root, worker.codex = Store(task), '.', object()
    worker.external_cancel = None
    worker.config = SimpleNamespace(checks=ChecksConfig())
    worker.log = lambda _: None
    worker.conflict_sandbox_runner = None
    return worker, task, pr, repo, Host(pr)


def test_conflict_without_isolation_never_calls_resolver(monkeypatch):
    worker, task, pr, repo, host = setup()
    def fail(**kwargs):
        raise AssertionError('unsafe resolver invocation')
    monkeypatch.setattr('handoff.conflict_resolution.resolve_conflicts', fail)
    worker._merge_once('task', task, repo, host, 1)
    assert task['result']['head_sha'] == 'a' * 40


def test_repair_records_pending_before_publishing_and_new_head(monkeypatch):
    worker, task, pr, repo, host = setup()
    worker.conflict_sandbox_runner = lambda *a, **kw: None
    new = 'c' * 40
    def resolve(**kwargs):
        assert kwargs['verify_pr'](task, repo, None, None, pr.head_sha, pr.base_sha)
        assert kwargs['before_push'](task, pr.head_sha, new)
        assert task['result']['conflict_resolution_pending']['new_head'] == new
        assert not kwargs['before_push'](task, pr.head_sha, new)
        assert kwargs['after_push'](task, SimpleNamespace(commit_sha=new, changed_paths=('src/x.py',)))
    monkeypatch.setattr('handoff.conflict_resolution.resolve_conflicts', resolve)
    worker._merge_once('task', task, repo, host, 1)
    assert task['result']['head_sha'] == new
    assert task['result']['conflict_resolution_pending'] is None


def test_unknown_pending_push_stops_before_query():
    worker, task, pr, repo, host = setup()
    task['result']['conflict_resolution_pending'] = {'old_head': 'a' * 40, 'new_head': 'c' * 40, 'base_sha': 'b' * 40}
    host.get_pr = lambda *a: (_ for _ in ()).throw(AssertionError('must not proceed'))
    worker._merge_once('task', task, repo, host, 1)
