"""PR 冲突回推原执行会话：目标选择、消息合成、发送通道与 worker 去重接线。"""
from types import SimpleNamespace

from handoff.config import ChecksConfig
from handoff.errors import HandoffError
from handoff.git_host import PRState
from handoff.worker import Worker, WorkerOptions

import handoff.conflict_delegate as cd


HEAD, BASE = 'a' * 40, 'b' * 40


def make_task(executor=None, session=None):
    result = {'branch': 'agent/task', 'head_sha': HEAD, 'pr_number': 1,
              'changed_paths': ['src/x.py'], 'checks': []}
    if executor:
        result['executor'] = executor
    if session:
        result['executor_session_id'] = session
        result['codex_thread_id'] = session
    return {'id': 'task-1', 'revision': 1, 'status': 'awaiting_merge',
            'target': {'base_ref': 'main', 'repo': 'org/api'},
            'result': result}


def make_pr():
    return PRState(number=1, url='https://github.com/org/api/pull/1', state='OPEN',
                   head_sha=HEAD, base_sha=BASE, head_ref='agent/task', base_ref='main',
                   head_repo='org/api', mergeable='CONFLICTING')


# -- 目标选择 ----------------------------------------------------------------

def test_target_dsh_accepts_only_session_ids():
    assert cd.conflict_delegate_target(make_task('dsh', 'session-abc')) == ('dsh', 'session-abc')
    # run-… 是执行句柄不是会话，禁止回推
    assert cd.conflict_delegate_target(make_task('dsh', 'run-abc')) == (None, None)
    assert cd.conflict_delegate_target(make_task('dsh', '')) == (None, None)


def test_target_codex_and_unknown_executor():
    assert cd.conflict_delegate_target(make_task('codex', 'thread-1')) == ('codex', 'thread-1')
    assert cd.conflict_delegate_target(make_task('zcode', 'whatever')) == (None, None)
    assert cd.conflict_delegate_target(make_task(None, None)) == (None, None)


# -- 消息合成 ----------------------------------------------------------------

def test_compose_message_contains_coordinates_and_hygiene():
    task = make_task('dsh', 'session-abc')
    task['result']['worktree'] = r'D:\wt\attempt-1'
    msg = cd.compose_conflict_message(task, 7, 'https://x/pull/7', 'agent/task', 'develop')
    assert 'PR #7' in msg and 'develop' in msg and 'agent/task' in msg
    assert r'D:\wt\attempt-1' in msg
    # 提交信息脱敏口径必须传达给执行会话
    assert '不要包含任务号' in msg
    assert '自动完成合并' in msg


# -- 发送通道 ----------------------------------------------------------------

def test_send_dsh_uses_bridge_with_idempotent_request_id(monkeypatch):
    captured = {}

    class FakeBridge:
        def __init__(self, url, token):
            captured['url'] = url
        def post(self, session_id, text, *, request_id, **kwargs):
            captured['session'] = session_id
            captured['request_id'] = request_id
            captured['text'] = text
            return {'accepted': True}

    monkeypatch.setattr(cd.DshBridge, 'from_config', classmethod(
        lambda cls, *, url=None, token_env=None, **kw: FakeBridge(url, 'tok')))
    config = SimpleNamespace(notifications=SimpleNamespace(
        dsh_bridge_url='http://127.0.0.1:1/prompt', dsh_bridge_token_env=None))
    task = make_task('dsh', 'session-abc')
    cd.send_conflict_delegate(task=task, pr_number=1, pr=make_pr(),
                              config=config, executor='dsh', session='session-abc')
    assert captured['session'] == 'session-abc'
    assert 'task-1' in captured['request_id'] and BASE[:12] in captured['request_id']
    assert 'PR #1' in captured['text']


def test_send_codex_failure_raises_with_stderr(monkeypatch):
    monkeypatch.setattr(cd, '_require_codex', lambda: 'codex-cli')

    def fake_run(argv, timeout=None, check_env=None):
        assert '--thread' in argv and 'thread-1' in argv
        return SimpleNamespace(ok=False, stderr='boom')

    monkeypatch.setattr(cd, 'run', fake_run)
    config = SimpleNamespace(notifications=SimpleNamespace(dsh_bridge_url=None, dsh_bridge_token_env=None))
    try:
        cd.send_conflict_delegate(task=make_task('codex', 'thread-1'), pr_number=1,
                                  pr=make_pr(), config=config, executor='codex', session='thread-1')
    except HandoffError as exc:
        assert 'codex queue' in exc.message and 'boom' in (exc.context.get('stderr') or '')
    else:
        raise AssertionError('expected HandoffError')


# -- worker 接线：去重 / 失败记录 / 开关 --------------------------------------

class Store:
    def __init__(self, task):
        self.task = task
        self.updates = []
    def get(self, _):
        import copy
        return copy.deepcopy(self.task)
    def record_observation(self, task_id, *, current, event_type, **kwargs):
        assert task_id == self.task['id'] and current(self.task)
        self.updates.append(event_type)
        return True
    def update(self, _, *, expected_revision, mutate, event_type=None, **kwargs):
        import copy
        assert expected_revision == self.task['revision']
        mutate(self.task)
        self.task['revision'] += 1
        self.updates.append(event_type)
        return copy.deepcopy(self.task)


def make_worker(task, sent=None):
    worker = Worker.__new__(Worker)
    worker.options = WorkerOptions(worker_id='test')
    worker.store, worker.root, worker.codex = Store(task), '.', object()
    worker.external_cancel = None
    worker.config = SimpleNamespace(checks=ChecksConfig())
    worker.logs = []
    worker.log = worker.logs.append
    worker.conflict_sandbox_runner = None
    worker._sent = sent if sent is not None else []
    return worker


def test_delegate_sends_once_per_base_and_records_marker(monkeypatch):
    task = make_task('dsh', 'session-abc')
    worker = make_worker(task)

    def fake_send(**kwargs):
        worker._sent.append(kwargs)
    monkeypatch.setattr('handoff.conflict_delegate.send_conflict_delegate', fake_send)

    pr = make_pr()
    worker._delegate_pr_conflict(task, 1, pr)
    assert len(worker._sent) == 1
    assert task['result']['conflict_delegate_notified']['base_sha'] == BASE
    assert worker.store.updates == ['merge.conflict_delegated']

    # 同一冲突来源（同 PR base）再试：不重复回推
    worker._delegate_pr_conflict(task, 1, pr)
    assert len(worker._sent) == 1
    # develop 又前进产生新冲突：允许再次回推
    pr2 = make_pr()
    pr2.base_sha = 'c' * 40
    worker._delegate_pr_conflict(task, 1, pr2)
    assert len(worker._sent) == 2


def test_delegate_failure_records_merge_blocked_without_marker(monkeypatch):
    task = make_task('dsh', 'session-abc')
    worker = make_worker(task)

    def fail(**kwargs):
        raise HandoffError('bridge offline')
    monkeypatch.setattr('handoff.conflict_delegate.send_conflict_delegate', fail)

    worker._delegate_pr_conflict(task, 1, make_pr())
    assert worker.store.updates == ['merge.blocked']
    assert 'conflict_delegate_notified' not in task['result']
    assert any('bridge offline' in line for line in worker.logs)


def test_delegate_skips_when_no_usable_session(monkeypatch):
    task = make_task('dsh', 'run-not-a-session')
    worker = make_worker(task)
    monkeypatch.setattr('handoff.conflict_delegate.send_conflict_delegate',
                        lambda **_: (_ for _ in ()).throw(AssertionError('must not send')))
    worker._delegate_pr_conflict(task, 1, make_pr())
    assert worker.store.updates == ['merge.blocked']


def test_merge_once_respects_notify_switch(monkeypatch):
    task = make_task('dsh', 'session-abc')
    worker = make_worker(task)
    worker.options.notify_session_on_conflict = False
    monkeypatch.setattr('handoff.conflict_delegate.send_conflict_delegate',
                        lambda **_: (_ for _ in ()).throw(AssertionError('must not send')))
    pr = make_pr()
    host = SimpleNamespace(get_pr=lambda *a: pr)
    repo = SimpleNamespace(id='org/api', pr_base_ref='main')
    assert worker._merge_once('task-1', task, repo, host, 1) is False
    assert worker.store.updates == [] and 'conflict_delegate_notified' not in task['result']


def test_merge_once_delegates_when_sandbox_absent(monkeypatch):
    task = make_task('dsh', 'session-abc')
    worker = make_worker(task)
    monkeypatch.setattr('handoff.conflict_delegate.send_conflict_delegate', lambda **kwargs: None)
    pr = make_pr()
    host = SimpleNamespace(get_pr=lambda *a: pr)
    repo = SimpleNamespace(id='org/api', pr_base_ref='main')
    assert worker._merge_once('task-1', task, repo, host, 1) is False
    assert task['result']['conflict_delegate_notified']['pr_number'] == 1


# -- 回推修复后的 head 对账 ---------------------------------------------------

def advanced_pr():
    pr = make_pr()
    pr.head_sha = 'd' * 40  # 回推会话修复后的新 head
    return pr


def test_reconcile_adopts_pushed_fix_head_and_clears_marker():
    task = make_task('dsh', 'session-abc')
    task['result']['conflict_delegate_notified'] = {
        'pr_number': 1, 'base_sha': BASE, 'at': '2026-12-23T00:00:00Z'}
    worker = make_worker(task)
    updated = worker._reconcile_delegated_head('task-1', task, advanced_pr())
    assert updated['result']['head_sha'] == 'd' * 40
    assert updated['result']['conflict_delegate_notified'] is None
    assert worker.store.updates == ['merge.conflict_fix_accepted']


def test_reconcile_ignores_head_mismatch_without_marker():
    task = make_task('dsh', 'session-abc')  # 无回推标记
    worker = make_worker(task)
    updated = worker._reconcile_delegated_head('task-1', task, advanced_pr())
    assert updated is task and updated['result']['head_sha'] == HEAD
    assert worker.store.updates == []


def test_reconcile_skips_when_head_unchanged_or_pr_closed():
    task = make_task('dsh', 'session-abc')
    task['result']['conflict_delegate_notified'] = {'pr_number': 1, 'base_sha': BASE}
    worker = make_worker(task)
    # head 未变：不动
    assert worker._reconcile_delegated_head('task-1', task, make_pr()) is task
    # PR 已关闭：不动
    closed = make_pr()
    closed.state = 'CLOSED'
    closed.head_sha = 'd' * 40
    assert worker._reconcile_delegated_head('task-1', task, closed) is task
    assert worker.store.updates == []
