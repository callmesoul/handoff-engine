"""Cross-process and cross-thread exclusion for the delivery merge pipeline.

All workers using the same handoff root share the lock. Lock files are retained;
the OS releases the actual lock on process exit, so no stale-file deletion is
needed. This cannot serialize independent hosts using different handoff roots.
"""
from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from pathlib import Path

from .timeutil import iso

_guard = threading.Lock()
_locks: dict[str, threading.Lock] = {}


def read_pending(root: Path) -> dict | None:
    path = Path(root) / '.handoff-run' / 'locks' / 'merge-pending.json'
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if (not isinstance(data, dict) or not isinstance(data.get('repo'), str)
                or not isinstance(data.get('task_id'), str) or not isinstance(data.get('pr_number'), int)):
            raise ValueError('invalid pending merge')
        return data
    except (OSError, ValueError) as exc:
        raise RuntimeError('无法读取串行合并记录，拒绝继续合并') from exc


def mark_pending(root: Path, task_id: str, repo: str, pr_number: int) -> None:
    path = Path(root) / '.handoff-run' / 'locks' / 'merge-pending.json'
    tmp = path.with_name(f'merge-pending.{os.getpid()}.{threading.get_ident()}.tmp')
    with open(tmp, 'x', encoding='utf-8') as file:
        json.dump({'task_id': task_id, 'repo': repo, 'pr_number': pr_number}, file)
        file.flush()
        os.fsync(file.fileno())
    os.replace(tmp, path)


def clear_pending(root: Path) -> None:
    (Path(root) / '.handoff-run' / 'locks' / 'merge-pending.json').unlink(missing_ok=True)


#: 合并推迟记录。与 merge-pending.json（平台侧合并进行中）分开：这一份记的是
#: 「本地没拿到合流锁，这次没试成」，用来决定下次什么时候再试、以及把原因留在
#: 交接仓里。字段：task_id / attempts / next_at / reason。
def _defer_path(root: Path) -> Path:
    return Path(root) / '.handoff-run' / 'locks' / 'merge-deferred.json'


def _write_deferrals(path: Path, data: dict[str, dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'merge-deferred.{os.getpid()}.{threading.get_ident()}.tmp')
    with open(tmp, 'x', encoding='utf-8') as file:
        json.dump(data, file, ensure_ascii=False)
        file.flush()
        os.fsync(file.fileno())
    os.replace(tmp, path)


def read_deferrals(root: Path) -> dict[str, dict]:
    path = _defer_path(root)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise RuntimeError('无法读取合并推迟记录，拒绝继续合并') from exc
    if not isinstance(data, dict):
        raise RuntimeError('合并推迟记录格式非法，拒绝继续合并')
    return {k: v for k, v in data.items() if isinstance(v, dict)}


def note_deferral(root: Path, task_id: str, *, reason: str, next_at: str) -> dict:
    """记下「这次没合并成」，并把下次重试时间推后。"""
    data = read_deferrals(root)
    attempts = int((data.get(task_id) or {}).get('attempts') or 0) + 1
    data[task_id] = {
        'attempts': attempts,
        'next_at': next_at,
        'reason': reason,
        'updated_at': iso(),
    }
    path = _defer_path(root)
    _write_deferrals(path, data)
    return data[task_id]


def clear_deferral(root: Path, task_id: str) -> None:
    data = read_deferrals(root)
    if task_id not in data:
        return
    data.pop(task_id, None)
    path = _defer_path(root)
    if not data:
        path.unlink(missing_ok=True)
        return
    _write_deferrals(path, data)


@contextmanager
def try_merge_lock(root: Path):
    lock_path = (Path(root).resolve() / '.handoff-run' / 'locks' / 'merge.lock')
    key = os.path.normcase(str(lock_path))
    with _guard:
        local = _locks.setdefault(key, threading.Lock())
    if not local.acquire(blocking=False):
        yield False
        return
    file = None
    locked = False
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        file = open(lock_path, 'a+b')
        if os.name == 'nt':
            import msvcrt
            # Byte-range locking requires one byte to exist; never truncate.
            if os.fstat(file.fileno()).st_size == 0:
                file.write(b'\0')
                file.flush()
            file.seek(0)
            try:
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                locked = True
            except OSError:
                pass
        else:
            import fcntl
            try:
                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except BlockingIOError:
                pass
        yield locked
    finally:
        if file is not None:
            if locked:
                if os.name == 'nt':
                    file.seek(0)
                    msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(file.fileno(), fcntl.LOCK_UN)
            file.close()
        local.release()
