"""Git 任务仓存储层。

业务代码不得直接读写 tasks/*.json。所有变更走这里，保证：

1. 每次更新先 fetch，校验当前 revision；
2. 原子写临时文件后 rename；
3. 任务快照与审计事件在同一个 commit 里；
4. push 非快进时重新读取并有限重试，绝不 force push。
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Callable, ContextManager, TypeVar

from . import ids, schema, state
from .config import Config
from .errors import (
    ConflictError,
    GitError,
    HandoffError,
    LeaseError,
    SchemaError,
    StoreSyncError,
    TaskNotFound,
)
from .gitcmd import git, git_binary, git_out, push_rejected, run
from .scope import resolve_scope
from .sanitize import clean, redact_obj
from .secrets import redact_task_secrets
from .timeutil import iso, now, parse

logger = logging.getLogger(__name__)
_TASK_ID_MAX_ATTEMPTS = 16
_TreeResult = TypeVar("_TreeResult")


@dataclass(frozen=True)
class Actor:
    kind: str
    id: str

    def as_dict(self) -> dict:
        return {"kind": self.kind, "id": self.id}


SYSTEM = Actor("system", "handoffctl")
CLI = Actor("user", "cli")


def _is_ancestor(root: Path, ancestor: str, descendant: str) -> bool:
    """`ancestor` 是否为 `descendant` 的祖先（含相等）。git 用退出码表达，不是错误。"""
    if not ancestor or not descendant:
        return False
    return git(root, "merge-base", "--is-ancestor", ancestor, descendant).ok


# 判断两份快照是否表达同一个事实时要忽略的字段:它们只记录"什么时候落的盘",
# 不承载任何业务判断。两端各跑一遍同一次验收,任务单与事件的差异**只**在这些
# 字段上(实测:started_at / duration_ms / updated_at / occurred_at / event_id)。
_VOLATILE_KEYS = frozenset(
    {
        "created_at",
        "updated_at",
        "occurred_at",
        "started_at",
        "finished_at",
        "duration_ms",
        "duration_seconds",
        "event_id",
    }
)


def _scrub_volatile(value):
    """递归剔掉时间/运行时字段,剩下的才是可比对的业务事实。"""
    if isinstance(value, dict):
        return {k: _scrub_volatile(v) for k, v in value.items() if k not in _VOLATILE_KEYS}
    if isinstance(value, list):
        return [_scrub_volatile(v) for v in value]
    return value


def _load_json_text(text: str | None) -> dict | None:
    if text is None:
        return None
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


class _CreateIDCollision(ConflictError):
    """Another clone published a different creation under our candidate ID."""


class _FatalConflict(ConflictError):
    """不可重试的 revision 冲突。

    与可重试的冲突（纯心跳推进 revision、push 非快进）区分开：这条意味着区间内
    还有心跳以外的写入，别人的改动就在眼前，重试只会把它覆盖掉。
    """


#: 同一 checkout 的跨进程互斥。`_transaction_lock` 只是**实例级** RLock：面板、
#: `cmd_deliver`（自己 new 一个 TaskStore）、CLI 子进程各自持锁，同一个工作区上
#: 照样会并发 `add/commit/reset --hard/rebase`。真实事故（2026-12-11
#: ho-20261211-01M9HH30H6NJ7CFC9VVNAE67PX）：执行器已经干完活，另一条写者
#: 在此期间推进了远端，于是本进程的 push 变成非快进——`sync()` 把它当致命错误
#: 抛出，worker 的 `still_owner()` 只读校验因此把整单判成 failed(internal)。
#: 锁文件放在 `.handoff-run/locks/`，与合并锁同一套约定：只保留文件，进程退出
#: 由操作系统释放实际锁，不需要清理残留文件。
_STORE_LOCK_TIMEOUT = 180.0
_STORE_LOCK_POLL = 0.05

_held_locks = threading.local()


def _store_lock_path(root: Path) -> Path:
    return Path(root) / ".handoff-run" / "locks" / "store.lock"


@contextmanager
def _store_file_lock(root: Path, *, timeout: float = _STORE_LOCK_TIMEOUT):
    """跨进程串行化同一个交接仓 checkout 上的 Git 事务（同线程可重入）。"""
    path = _store_lock_path(root)
    held = getattr(_held_locks, "paths", None)
    if held is None:
        held = _held_locks.paths = set()
    key = os.path.normcase(str(path))
    if key in held:
        # 同线程嵌套（`_write` 内部还会调 `sync`）：外层已经持有，直接放行，
        # 否则文件锁不可重入会把自己锁死。
        yield
        return

    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    locked = False
    try:
        if os.name == "nt":
            import msvcrt

            # 字节范围锁要求文件至少有一个字节；绝不截断别人的内容。
            if os.fstat(handle.fileno()).st_size == 0:
                handle.write(b"\0")
                handle.flush()
            deadline = time.monotonic() + timeout
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise ConflictError(
                            "交接仓被另一个进程长时间占用（等待 store 锁超时），请稍后重试"
                        ) from None
                    time.sleep(_STORE_LOCK_POLL)
        else:
            import fcntl

            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise ConflictError(
                            "交接仓被另一个进程长时间占用（等待 store 锁超时），请稍后重试"
                        ) from None
                    time.sleep(_STORE_LOCK_POLL)
        held.add(key)
        try:
            yield
        finally:
            held.discard(key)
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:  # noqa: BLE001 - 释放失败不影响正确性，进程退出会兜底
                pass
        handle.close()


def _serialized(method):
    """同一 checkout 的同步与提交串行执行，防止心跳重置未推送事务。

    两层锁：实例级 RLock 挡住同实例的多线程，跨进程文件锁挡住「面板 / CLI /
    `cmd_deliver` 各自的 TaskStore」在同一个工作区上的 Git 竞态。
    """
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self._transaction_lock, _store_file_lock(self.root):
            return method(self, *args, **kwargs)
    return locked


class TaskStore:
    def __init__(
        self,
        root: str | Path,
        config: Config,
        *,
        push: bool = True,
        actor: Actor = CLI,
        correlation_id: str | None = None,
        max_retries: int = 3,
        allow_dirty: bool = False,
        sync_wait_seconds: float | None = None,
    ):
        self.root = Path(root).resolve()
        self.config = config
        self.push_enabled = push
        self.actor = actor
        self.correlation_id = correlation_id
        self.max_retries = max_retries
        self.allow_dirty = allow_dirty
        configured_wait = getattr(config.store, "sync_wait_seconds", 900.0)
        self.sync_wait_seconds = max(
            0.0, float(configured_wait if sync_wait_seconds is None else sync_wait_seconds)
        )
        self.runtime_dir = self.root / ".handoff-run"
        self._remote_checked: bool | None = None
        self._transaction_lock = threading.RLock()

    # -- 路径 --------------------------------------------------------------
    @property
    def branch(self) -> str:
        return self.config.store.branch

    @property
    def tasks_dir(self) -> Path:
        return self.root / self.config.store.tasks_dir

    @property
    def events_dir(self) -> Path:
        return self.root / self.config.store.events_dir

    def task_path(self, task_id: str) -> Path:
        return self.tasks_dir / f"{task_id}.json"

    def new_task_id(self) -> str:
        """挑一个本地未占用的候选 ID；最终冲突检查由 create 负责。"""
        for _ in range(_TASK_ID_MAX_ATTEMPTS):
            candidate = ids.task_id()
            if not self.task_path(candidate).exists():
                return candidate
        raise ConflictError(f"生成任务 ID 连续撞号，已重试 {_TASK_ID_MAX_ATTEMPTS} 次")

    def event_dir(self, task_id: str) -> Path:
        return self.events_dir / task_id

    def lease_path(self, task_id: str) -> Path:
        return self.runtime_dir / "leases" / f"{task_id}.json"

    def _conversation_path(self, task_id: str) -> str:
        return f"conversations/{task_id}.json"

    # -- Git ---------------------------------------------------------------
    def has_remote(self) -> bool:
        if self._remote_checked is not None:
            return self._remote_checked
        res = git(self.root, "remote", "get-url", self.config.store.remote)
        self._remote_checked = res.ok
        return self._remote_checked

    @_serialized
    def sync(self) -> None:
        """把工作目录对齐到远端主分支。只允许在专用 clone 里执行。

        关键约束：本地已提交但尚未推送的提交不能丢。面板常驻轮询、CLI 长验收
        会并发 sync 同一个 clone，无脑 `reset --hard <remote>/<branch>` 会把对端
        刚写完还没 push 出去的状态回滚掉——表现为「明明写了 verifying，读回来
        还是 deployed」，后续写入就会撞非法状态跳转。

        非快进不是终局：另一个写者在我们 fetch 之后、push 之前推进了远端，本地
        提交本身是有效的。这种情况下「重新读取后重试」——重新 fetch、把本地提交
        rebase 到新远端之上、再 push。旧实现直接把 ConflictError 抛给调用方，而
        调用方（worker 的租约校验）把它当成致命错误，于是一个**已经干完活**的任务
        被写成 failed(internal)（2026-12-11 的真实事故）。重试有上限，绝不
        force push：真的化解不了（本地独有内容与远端冲突）仍然停下来等人处理。

        远端**不可达**（fetch/push 连不通）也不是终局：它通常几分钟就自己恢复。
        在 `sync_wait_seconds` 预算内按指数退避原地重试，期间调用方只是变慢，
        不会失败——执行到一半的任务因此可以跨过一次网络闪断继续交付，而不是被
        判成 failed(workspace) 整单重做。预算耗尽才抛 StoreSyncError。
        """
        if not self.has_remote():
            return
        deadline = time.monotonic() + self.sync_wait_seconds
        wait_seconds = 5.0
        conflict_attempts = 0
        last_conflict: ConflictError | None = None
        while True:
            try:
                self._sync_once()
                return
            except ConflictError as exc:
                last_conflict = exc
                conflict_attempts += 1
                if conflict_attempts >= self.max_retries:
                    break
                logger.warning(
                    "交接仓同步遇到并发写入（第 %d/%d 次），重新读取后重试: %s",
                    conflict_attempts,
                    self.max_retries,
                    exc.message,
                )
                time.sleep(min(0.2 * conflict_attempts, 1.0))
            except StoreSyncError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                logger.warning(
                    "交接仓远端暂不可达，%.0f 秒后重试同步（预算还剩 %.0f 秒）: %s",
                    wait_seconds,
                    remaining,
                    clean(exc.message, 300),
                )
                time.sleep(min(wait_seconds, remaining))
                wait_seconds = min(wait_seconds * 2, 30.0)
                # 连接恢复后重新开始计数：并发冲突的重试上限只针对「远端可达
                # 却一直撞车」的情形，不该被等待期消耗掉。
                conflict_attempts = 0
        raise ConflictError(
            f"交接仓同步连续 {self.max_retries} 次被并发写入打断，请稍后重试",
            detail=last_conflict.message if last_conflict else "",
        )

    def _sync_once(self, *, push: bool = True, creating: tuple[str, str] | None = None) -> None:
        """sync 的单轮实现：fetch → 判定本地与远端的关系 → 对齐或推送。

        `push=False` 只做对齐、不推送：`_push()` 的重试路径用它把本地提交挪到
        新远端之上，避免「sync 推 → 被拒 → sync 再推」的递归。
        """
        remote = self.config.store.remote
        # 只看已跟踪文件的改动：reset --hard / rebase / checkout 都会毁掉它们；
        # 未跟踪文件本身不受影响。
        dirty = git(self.root, "status", "--porcelain", "-uno").stdout.strip()
        # 进程被杀在「写文件 → commit」之间会留下**已暂存未提交**的索引。它不是人的
        # 未提交改动，却和后者一样让每个 sync 都抛 git_error：面板的自动推进、
        # CLI 的 show、验收、合并全部停摆，一停就是几个小时（2026-12-02 的
        # ho-20261202-01M8T5HARB0NZFNVGJ3ZS03TFB 就是这样卡住的）。
        # 修法是**提交**而不是丢弃：把孤儿索引原样变成一个提交，工作区立刻回到
        # 干净状态，随后照常走「本地领先 → push」；哪怕判断错了，数据也只是一次
        # 提交，随时可 revert，不存在被 reset 销毁的可能。
        if dirty and self._recover_interrupted_commit():
            dirty = git(self.root, "status", "--porcelain", "-uno").stdout.strip()
        if dirty:
            if not self.allow_dirty:
                raise GitError(
                    "工作区有未提交改动，拒绝 reset --hard。请使用交接仓的专用 clone。",
                    stderr=clean(dirty),
                )
            # allow_dirty=True 只表示"允许在有未提交改动的工作区里读写任务单"，
            # 绝不代表可以重置它。历史上这里只跳过了上面的检查、却继续执行下面的
            # reset --hard，把 24 个未提交的源码改动全部销毁。fetch 是无害的，
            # 照常做；但 reset / rebase / checkout 会改写工作区，必须整体跳过。
            fetch = git(self.root, "fetch", "--prune", remote, timeout=120)
            if not fetch.ok:
                raise StoreSyncError(
                    "git fetch 失败", stderr=clean(fetch.stderr), returncode=fetch.returncode
                )
            return
        fetch = git(self.root, "fetch", "--prune", remote, timeout=120)
        if not fetch.ok:
            raise StoreSyncError("git fetch 失败", stderr=clean(fetch.stderr), returncode=fetch.returncode)
        target = f"{remote}/{self.branch}"
        verify = git(self.root, "rev-parse", "--verify", target)
        if not verify.ok:
            raise GitError(f"远端分支不存在: {target}", stderr=clean(verify.stderr))

        head = git(self.root, "rev-parse", "HEAD").stdout.strip()
        latest = git(self.root, "rev-parse", target).stdout.strip()
        if head and head == latest:
            return

        # 新建同 ID 不是旧 revision，也不是重复事件。先于普通 rebase/去重判断，
        # 否则远端一旦推进到 r2，就可能被误判为本次创建已发布。
        if creating is not None:
            task_id, event_rel = creating
            task_rel = self.task_path(task_id).relative_to(self.root).as_posix()
            remote_event = self._blob_sha(target, event_rel)
            if self._blob_sha(target, task_rel) and (
                remote_event is None or remote_event != self._blob_sha("HEAD", event_rel)
            ):
                raise _CreateIDCollision(f"任务已存在: {task_id}", task_id=task_id)

        # 本地领先（远端是本地 HEAD 的祖先）：必须先推送保住提交，绝不能 reset。
        if head and latest and _is_ancestor(self.root, latest, head):
            if push:
                self._push()
            return

        # 本地落后或分叉：确保停在目标分支上再快进/变基。
        checkout = git(self.root, "checkout", "-q", self.branch)
        if not checkout.ok:
            raise GitError("切换分支失败", stderr=clean(checkout.stderr))
        if not head or _is_ancestor(self.root, head, latest):
            # 纯快进，reset 不会丢任何提交。
            reset = git(self.root, "reset", "--hard", target)
            if not reset.ok:
                raise GitError("reset --hard 失败", stderr=clean(reset.stderr))
            return

        # 真分叉：两边都有独有提交，用 rebase 合并，冲突则中止并报错（不静默丢数据）。
        rebase = git(self.root, "rebase", target)
        if not rebase.ok:
            git(self.root, "rebase", "--abort")
            # 冲突里有一类是"语义重复":两端各写了一遍同一个事实(典型是两边同时跑了
            # 同一次验收,各自落地一份等价快照 + 自己的 event_id),本地这些提交不含
            # 任何远端没有的信息。硬失败会把整个 clone 卡死——listener 每轮
            # rebase→abort,CLI/面板读任务永远报同一句错,直到人工介入(实际发生过)。
            # 只有**每个**本地独有文件都能证明是重复时才自动化解,否则照旧人工处理。
            redundant, reasons = self._diverges_only_by_duplicates(target)
            if redundant:
                head_now = git_out(self.root, "rev-parse", "HEAD")
                backup = self._keep_backup_ref(head_now)
                reset = git(self.root, "reset", "--hard", target)
                if not reset.ok:
                    raise GitError("reset --hard 失败", stderr=clean(reset.stderr))
                logger.warning(
                    "交接仓分叉仅由语义重复构成,已丢弃本地重复提交并对齐远端: %s;"
                    "原提交留存为 %s,需要时可查回",
                    "; ".join(reasons),
                    backup or f"<备份引用创建失败> {head_now}",
                )
                return
            logger.warning("交接仓分叉无法自动化解: %s", "; ".join(reasons))
            raise GitError(
                "本地未推送提交与远端分叉，rebase 失败，请人工处理该 clone",
                stderr=clean(rebase.stderr),
                returncode=rebase.returncode,
            )

        # rebase 成功：本地独有提交已经挪到新远端之上，重新变成「本地领先」。
        # `push=False` 是 `_push()` 的重试路径，由调用方接着推；普通 sync 在这里
        # 自己推上去，否则本地会留下一批未推送提交（面板随即报「先推上去再拉取」）。
        if push:
            self._push()

    # -- 分叉判定 ----------------------------------------------------------
    def _store_dirs(self) -> tuple[str, ...]:
        return tuple(
            str(d).strip("/").replace("\\", "/")
            for d in (
                self.config.store.tasks_dir,
                self.config.store.events_dir,
                self.config.store.contracts_dir,
                self.config.store.artifacts_dir,
            )
        )

    def _recover_interrupted_commit(self) -> bool:
        """把进程崩溃遗留的**已暂存**改动补成一次提交，让 sync 重新可用。

        为什么只提交、绝不丢弃：这些改动就是本 clone 自己写出来的任务单与事件，
        内容和它被杀之前完全一致（`_atomic_write` 写完才 add，add 完才 commit）。
        丢弃等于让一次恰好落在窗口里的写入凭空消失；补提交则把「本来要落地的那次
        提交」补上，工作区立刻干净，后续 sync 照常走「本地领先 → push」。
        哪怕判断有误，代价也只是一次可 revert 的提交，而不是丢失数据。

        条件刻意收窄，宁可报错也不乱提交：
        - 暂存区里只有任务/事件/契约/产物目录下的文件（别的目录不是本层写的）；
        - 工作区与索引一致（只要还有未暂存改动，就说明有人在编辑工作区，
          这不是「写文件→commit」之间被杀，提交会把两件事混成一件）。
        """
        staged = git(self.root, "diff", "--cached", "--name-only").stdout.strip()
        if not staged:
            return False
        paths = [line.strip().replace("\\", "/") for line in staged.splitlines() if line.strip()]
        dirs = self._store_dirs()
        outside = [
            path for path in paths if not any(path == d or path.startswith(d + "/") for d in dirs)
        ]
        if outside:
            logger.warning(
                "交接仓索引里有非任务目录的暂存改动，不自动补提交（请人工确认）: %s",
                "; ".join(outside[:5]),
            )
            return False
        # porcelain 第二位是工作区状态；非空格即存在未暂存改动。
        for line in git(self.root, "status", "--porcelain", "-uno").stdout.splitlines():
            if not line.strip():
                continue
            if len(line) < 2 or line[1] != " ":
                logger.warning("交接仓有未暂存改动，不自动补提交（请人工确认）: %s", clean(line, 200))
                return False
        commit = git(
            self.root,
            "commit",
            "-m",
            f"handoff: 补提交进程中断遗留的暂存改动（{len(paths)} 个文件，内容未改动）",
        )
        if not commit.ok:
            logger.warning("交接仓自动补提交失败: %s", clean(commit.stderr, 300))
            return False
        logger.warning(
            "交接仓发现中断遗留的暂存改动，已补提交为一次可回溯的 commit: %s",
            ", ".join(paths[:5]) + (" …" if len(paths) > 5 else ""),
        )
        return True

    def _blob_text(self, rev: str, rel: str) -> str | None:
        """读某个 commit 里指定路径的内容;不存在返回 None。"""
        res = git(self.root, "show", f"{rev}:{rel}")
        return res.stdout if res.ok else None

    def _blob_sha(self, rev: str, rel: str) -> str | None:
        res = git(self.root, "rev-parse", f"{rev}:{rel}")
        return res.stdout.strip() if res.ok else None

    def _remote_paths(self, rev: str, prefix: str) -> list[str]:
        res = git(self.root, "ls-tree", "-r", "--name-only", rev, "--", prefix)
        if not res.ok:
            return []
        return [line.strip() for line in res.stdout.splitlines() if line.strip()]

    def _tree_paths(self, rev: str, *paths: str) -> list[str]:
        listing = git(
            self.root, "ls-tree", "-r", "-z", "--name-only", rev, "--",
            *(f":(literal){path}" for path in paths), check=True,
        )
        return [path for path in listing.stdout.split("\0") if path]

    def _build_tree_commit(self, base: str, changes: dict[str, str | None], message: str) -> str:
        """Build a candidate without changing HEAD, the checkout or its real index."""
        with tempfile.TemporaryDirectory(prefix="handoff-index-") as temp:
            env = {"GIT_INDEX_FILE": str(Path(temp, "index"))}

            def index_git(*args: str, input_bytes: bytes | None = None) -> str:
                result = run([git_binary(), *args], cwd=self.root, env=env, input_bytes=input_bytes)
                if not result.ok:
                    raise GitError(
                        f"git {args[0]} 失败", stderr=clean(result.stderr), returncode=result.returncode,
                    )
                return result.stdout.strip()

            index_git("read-tree", base)
            index_entries = []
            for path, body in changes.items():
                if body is None:
                    index_entries.append(f"0 {'0' * len(base)}\t{path}\0")
                else:
                    # Plumbing hashes stdin as-is: do not let Windows turn LF into CRLF.
                    blob = index_git("hash-object", "-w", "--stdin", input_bytes=body.encode("utf-8"))
                    index_entries.append(f"100644 {blob}\t{path}\0")
            index_git("update-index", "-z", "--index-info", input_bytes="".join(index_entries).encode("utf-8"))
            tree = index_git("write-tree")
            self._assert_publish_lf(base, tree)
            return index_git("commit-tree", tree, "-p", base, "-m", message)

    def _assert_publish_lf(self, base: str, target: str) -> None:
        """Refuse any candidate/pending commit that adds or changes text with CRLF."""
        changed = git(
            self.root, "diff-tree", "--no-commit-id", "-r", "--numstat", "-z", "--no-renames",
            "--diff-filter=AMT", base, target,
        )
        if not changed.ok:
            raise GitError("无法校验交接仓发布内容", stderr=clean(changed.stderr), returncode=changed.returncode)
        for record in changed.stdout.split("\0"):
            if not record:
                continue
            fields = record.split("\t", 2)
            if len(fields) != 3:
                raise GitError("无法解析交接仓发布内容校验结果")
            added, deleted, path = fields
            # Git reports "-" for binary blobs. Binary attachments remain
            # allowed; only new/changed text must use LF on every publisher.
            if added == "-" or deleted == "-":
                continue
            blob = git(self.root, "cat-file", "blob", f"{target}:{path}", input_bytes=b"")
            if not blob.ok:
                raise GitError(
                    "无法读取待发布的交接仓文本", stderr=clean(blob.stderr), returncode=blob.returncode,
                )
            if "\r\n" in blob.stdout:
                raise GitError(f"拒绝发布含 CRLF 的文本文件，请使用 LF: {path}")

    def _tree_head(self) -> str:
        remote = self.config.store.remote
        ref = f"refs/remotes/{remote}/{self.branch}" if self.push_enabled and self.has_remote() else "HEAD"
        return git_out(self.root, "rev-parse", "--verify", ref)

    @_serialized
    def _tree_transaction(
        self,
        prepare: Callable[[str], tuple[dict[str, str | None], _TreeResult, str]],
        *, commit_guard: Callable[[], ContextManager[None]] | None = None,
    ) -> tuple[_TreeResult, str | None]:
        """Publish a mutation prepared against one head of the fast-forward-only branch.

        A losing candidate is never left on a checked-out branch for sync to
        rebase. Retrying calls ``prepare`` again on the winner's Git tree, so
        concurrent claims and deletions are decided again, not text-merged.
        A process interrupted after a successful push can reread the remote.
        """
        use_remote = self.push_enabled and self.has_remote()
        remote = self.config.store.remote
        for _ in range(max(1, self.max_retries)):
            self.sync()
            base = self._tree_head()
            # The store lock is already held, as in create's session binding
            # transaction. Release a local guard before retrying Git sync.
            with commit_guard() if commit_guard is not None else nullcontext():
                changes, result, message = prepare(base)
                if not changes:
                    return result, None
                sha = self._build_tree_commit(base, changes, message)
                if use_remote:
                    pushed = git(self.root, "push", "--porcelain", remote, f"{sha}:refs/heads/{self.branch}")
                    if not pushed.ok:
                        output = pushed.stdout + pushed.stderr
                        if any(mark in output for mark in ("(fetch first)", "(non-fast-forward)", "(failed to update ref)", "(incorrect old value provided)", "cannot lock ref")):
                            continue
                        raise StoreSyncError(
                            "git push 失败", stderr=clean(output), returncode=pushed.returncode,
                        )
                    # The push is the commit point. Refresh a clean checkout without
                    # undoing or reporting failure for the already-published write.
                    try:
                        if git_out(self.root, "rev-parse", "HEAD") == base and not git_out(
                            self.root, "status", "--porcelain", "-uno",
                        ):
                            git(self.root, "reset", "--keep", sha, check=True)
                    except GitError as exc:
                        logger.warning("交接仓已提交，更新工作区失败: %s", clean(exc.stderr or exc.message, 300))
                else:
                    if git_out(self.root, "status", "--porcelain", "-uno"):
                        raise GitError("工作区有未提交改动，拒绝更新本地交接仓事务")
                    if git_out(self.root, "rev-parse", "HEAD") != base:
                        continue
                    git(self.root, "merge", "--ff-only", sha, check=True)
                return result, sha
        raise ConflictError(f"交接仓并发更新冲突，已重试 {self.max_retries} 次")

    def _event_twin(self, target: str, rel: str, local_event: dict) -> str | None:
        """同一任务的事件目录里,远端有没有表达同一事实的另一个 event_id。"""
        key = (
            local_event.get("type"),
            local_event.get("task_revision"),
            local_event.get("from_status"),
            local_event.get("to_status"),
        )
        for name in self._remote_paths(target, str(Path(rel).parent)):
            if name == rel:
                continue
            other = _load_json_text(self._blob_text(target, name))
            if other is None:
                continue
            if (
                other.get("type"),
                other.get("task_revision"),
                other.get("from_status"),
                other.get("to_status"),
            ) == key:
                # 同一任务版本可观察到多个部署 SHA；不能把另一份证明当成重复事件。
                if local_event.get("type") == "deployment.completed" and (
                    other.get("metadata") != local_event.get("metadata")
                    or other.get("attempt") != local_event.get("attempt")
                    or (other.get("actor") or {}).get("kind") != (local_event.get("actor") or {}).get("kind")
                ):
                    continue
                return Path(name).name
        return None

    def _duplicate_reason(self, target: str, base: str, rel: str) -> str | None:
        """`rel` 的本地独有改动是不是"远端已有的事实"?是就返回原因,否则 None。

        一律从 git 对象读内容(不读工作区),判定与工作区是否干净无关。
        """
        tasks_prefix = f"{self.config.store.tasks_dir.strip('/')}/"
        events_prefix = f"{self.config.store.events_dir.strip('/')}/"
        if rel.startswith(events_prefix):
            # 事件文件名带 ULID,同一个事实在两端天然是两个不同的文件名,所以不能拿
            # "远端有没有这个路径"当判据,只能按 (task_revision, type, 前后状态) 找兄弟。
            local_event = _load_json_text(self._blob_text("HEAD", rel))
            if local_event is None:
                return None
            remote_text = self._blob_text(target, rel)
            remote_event = _load_json_text(remote_text) if remote_text is not None else None
            if remote_event is not None and _scrub_volatile(local_event) == _scrub_volatile(remote_event):
                return f"{rel}: 远端已有等价事件"
            twin = self._event_twin(target, rel, local_event)
            if twin:
                return f"{rel}: 远端 {twin} 是同一 task_revision + 同类型的事件"
            return None
        remote_text = self._blob_text(target, rel)
        if remote_text is None:
            # 远端根本没有这个文件:这是本地新增(新任务单/新材料),reset 会丢掉真实信息。
            return None
        if rel.startswith(tasks_prefix):
            # 共祖上没有该任务：两边都是创建，不能用 revision 判断同一个任务的新旧。
            # 覆盖 --no-push 或进程中断后由常规 sync 重推的场景。
            if not self._blob_sha(base, rel):
                return None
            local_doc = _load_json_text(self._blob_text("HEAD", rel))
            remote_doc = _load_json_text(remote_text)
            if local_doc is None or remote_doc is None:
                return None
            if _scrub_volatile(local_doc) == _scrub_volatile(remote_doc):
                return f"{rel}: 任务单剥掉时间字段后与远端逐字段相同"
            local_rev = local_doc.get("revision")
            remote_rev = remote_doc.get("revision")
            if isinstance(local_rev, int) and isinstance(remote_rev, int) and remote_rev > local_rev:
                return f"{rel}: 远端已是更新的 r{remote_rev}(本地 r{local_rev}),旧快照已过期"
            return None
        local_blob = self._blob_sha("HEAD", rel)
        if local_blob and local_blob == self._blob_sha(target, rel):
            return f"{rel}: 内容与远端完全一致"
        return None

    def _diverges_only_by_duplicates(self, target: str) -> tuple[bool, list[str]]:
        """本地独有提交是不是整批"语义重复"——不含任何远端没有的信息。"""
        merge_base = git(self.root, "merge-base", "HEAD", target)
        if not merge_base.ok:
            return False, ["无法确定与远端的共同祖先"]
        base = merge_base.stdout.strip()
        diff = git(self.root, "diff", "--name-only", base, "HEAD")
        if not diff.ok:
            return False, ["无法列出本地独有改动"]
        changed = [line.strip() for line in diff.stdout.splitlines() if line.strip()]
        if not changed:
            return True, ["本地独有提交不含任何文件变化(空提交)"]
        reasons: list[str] = []
        for rel in changed:
            reason = self._duplicate_reason(target, base, rel)
            if reason is None:
                return False, [f"{rel}: 含远端没有的信息,必须人工处理"]
            reasons.append(reason)
        return True, reasons

    def _keep_backup_ref(self, head: str) -> str:
        """自动丢弃重复提交前先留引用,保住事后可查、可恢复。"""
        if not head:
            return ""
        stamp = now().strftime("%Y%m%dT%H%M%S")
        ref = f"refs/handoff-backup/{stamp}-{head[:12]}"
        return ref if git(self.root, "update-ref", ref, head).ok else ""

    def task_commit(self, task_id: str) -> str:
        """该任务单最后一次落盘的 commit（补发完成通知用）。

        `_commit` 只是 `_write` 的内存回传字段，不落任务单 JSON，所以从磁盘读
        出来的任务永远拿不到它。这里改从交接仓 git 历史反查：优先取已推送
        分支上的最后一次变更（补发时才不会指向一个远端不存在的提交），
        退而取 HEAD。
        """
        rel = f"{self.config.store.tasks_dir}/{task_id}.json"
        refs: list[str] = []
        if self.has_remote():
            refs.append(f"{self.config.store.remote}/{self.branch}")
        refs.append("HEAD")
        for ref in refs:
            res = git(self.root, "log", "-1", "--format=%H", ref, "--", rel)
            sha = res.stdout.strip() if res.ok else ""
            if re.fullmatch(r"[0-9a-f]{40}", sha):
                return sha
        return ""

    def _commit(self, message: str, *, paths: list[Path] | None = None) -> str | None:
        dirs = [
            self.config.store.tasks_dir,
            self.config.store.events_dir,
            self.config.store.contracts_dir,
            self.config.store.artifacts_dir,
        ]
        add_args = ["add", "-A", "--"]
        pathspecs = [f":(literal){path.relative_to(self.root).as_posix()}" for path in paths or []]
        if paths is None:
            add_args.extend(d for d in dirs if (self.root / d).exists())
        else:
            add_args.extend(pathspecs)
        # _atomic_write 的 .tmp-*.json 可能正躺在这些目录里，-A 会把它们一并加进版本库。
        # 曾因此把某任务的 failed 旧快照提交进 tasks/，列表里凭空多出一条同 id 任务。
        add_args.append(":(exclude)**/.tmp-*")
        added = git(self.root, *add_args)
        if not added.ok:
            raise GitError("git add 失败", stderr=clean(added.stderr))
        staged = git(self.root, "diff", "--cached", "--name-only", "--", *pathspecs)
        if not staged.stdout.strip():
            return None
        commit_args = ["--only", "--", *pathspecs] if paths is not None else []
        commit = git(self.root, "commit", "-m", message, *commit_args)
        if not commit.ok:
            raise GitError("git commit 失败", stderr=clean(commit.stderr))
        sha = git_out(self.root, "rev-parse", "HEAD")
        # 全新交接仓的首个提交没有 HEAD^；CRLF 校验改对空树跑，守门不缺位。
        parent = git(self.root, "rev-parse", "--verify", "--quiet", "HEAD^")
        base = parent.stdout.strip() if parent.ok else "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
        self._assert_publish_lf(base, sha)
        return sha

    def _push(self, *, creating: tuple[str, str] | None = None) -> None:
        """把本地提交推上远端主分支。

        非快进**不是**终局：本地提交已经落地且内容有效，只是远端在 fetch 之后又被
        推进了。这里重新 fetch、把本地提交 rebase 到新远端之上、再 push 一次，
        有限次重试。绝不 force push——真化解不了（本地内容与远端冲突）时仍然抛出，
        交给人工处理。旧实现一撞非快进就抛给调用方，而调用方（worker 的租约校验）
        把它当致命错误，于是一个已经干完活的任务被写成 failed(internal)。
        """
        if not self.push_enabled or not self.has_remote():
            return
        remote = self.config.store.remote
        last: Result | None = None
        for attempt in range(1, self.max_retries + 1):
            # Old writers may have left CRLF commits locally before this guard
            # was deployed. Recheck after every rebase, before every push.
            target = f"{remote}/{self.branch}"
            pending = git(self.root, "rev-list", "--reverse", "--parents", f"{target}..HEAD")
            if not pending.ok:
                raise GitError(
                    "无法校验待推送的交接仓提交", stderr=clean(pending.stderr), returncode=pending.returncode,
                )
            for line in pending.stdout.splitlines():
                commit, *parents = line.split()
                if parents:
                    self._assert_publish_lf(parents[0], commit)
            res = git(self.root, "push", remote, f"HEAD:{self.branch}", timeout=120)
            if res.ok:
                return
            if not push_rejected(res):
                raise StoreSyncError("git push 失败", stderr=clean(res.stderr), returncode=res.returncode)
            last = res
            if attempt >= self.max_retries and creating is None:
                break
            logger.warning(
                "任务仓 push 被拒（非快进，第 %d/%d 次），重新读取远端后重试: %s",
                attempt,
                self.max_retries,
                clean(res.stderr, 300),
            )
            # 把本地提交挪到新远端之上；_sync_once 内部已含 fetch 与分叉判定，
            # 真正的冲突（本地独有内容撞车）会在那里抛 GitError 停下等人处理。
            if creating is None:
                self._sync_once(push=False)
            else:
                self._sync_once(push=False, creating=creating)
        raise ConflictError(
            f"任务仓 push 连续 {self.max_retries} 次被拒（非快进），请人工处理该 clone",
            stderr=clean(last.stderr if last else "", 1000),
        )

    def _atomic_write(self, path: Path, payload: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=False)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            self._replace_with_retry(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    @staticmethod
    def _replace_with_retry(src: str, dst: Path, *, attempts: int = 6, base_delay: float = 0.05) -> None:
        """os.replace 的 Windows 加固。

        Windows 上目标文件被任何进程打开（哪怕只是读）时 os.replace 会抛
        PermissionError [WinError 5]：CLI 的 show/list、面板轮询 peek、杀毒软件
        扫描 .tmp-*.json 都可能恰好撞上。这些占用都是毫秒级的瞬态，重试就能
        过去；不重试则整个 attempt 被 internal 失败判死
        （ho-20261228-Z1J1277Z attempt 4 就是这样折掉的）。
        """
        attempts = max(1, attempts)
        for i in range(attempts):
            try:
                os.replace(src, dst)
                return
            except PermissionError:
                if i + 1 == attempts:
                    raise
                time.sleep(base_delay * (2 ** i))

    # -- 读取 --------------------------------------------------------------
    def _read(self, task_id: str) -> dict:
        path = self.task_path(task_id)
        if not path.is_file():
            raise TaskNotFound(f"任务单不存在: {task_id}", task_id=task_id)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except json.JSONDecodeError as exc:
            raise SchemaError(f"{task_id}: 任务单不是合法 JSON: {exc}", task_id=task_id) from exc

    @_serialized
    def get(self, task_id: str, *, sync: bool = True) -> dict:
        if sync:
            self.sync()
        return self._read(task_id)

    @_serialized
    def list_tasks(self, *, status: str | list[str] | None = None, sync: bool = True) -> list[dict]:
        if sync:
            self.sync()
        return self._scan(status)

    def peek(self, task_id: str) -> dict:
        """只读本地任务单：不加事务锁、不 sync。

        面板每次轮询都 sync（git fetch）要好几秒，会把 HTTP 线程全堵住，
        表现为"点了没反应"。只读视图走这里，快照旧一点没关系。
        """
        return self._read(task_id)

    def peek_tasks(self, *, status: str | list[str] | None = None) -> list[dict]:
        """只读本地任务列表，语义同 peek。"""
        return self._scan(status)

    def _scan(self, status: str | list[str] | None) -> list[dict]:
        wanted = {status} if isinstance(status, str) else set(status) if status else None
        out = []
        if not self.tasks_dir.is_dir():
            return out
        for path in sorted(self.tasks_dir.glob("*.json")):
            # _atomic_write 先写 .tmp-<rand>.json 再 rename；进程被硬杀时 finally 不执行，
            # 临时文件会残留在 tasks 目录。不跳过的话它会被当成一份旧任务读进来，
            # 同一个 id 就凭空多出第二条（且是过期快照）。
            if path.name.startswith("."):
                continue
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    task = json.load(fh)
            except (json.JSONDecodeError, OSError):
                continue
            if wanted and task.get("status") not in wanted:
                continue
            out.append(task)
        return out

    @_serialized
    def delete_tasks(self, task_ids: list[str] | None = None, *, delete_all: bool = False) -> dict:
        """原子删除任务及其 Git 内关联材料；提交历史仍可用于恢复。"""
        requested = list(dict.fromkeys(task_ids or []))
        if delete_all == bool(requested):
            raise SchemaError("删除时必须二选一：指定任务 ID，或使用 --all")
        invalid = [task_id for task_id in requested if not ids.is_task_id(task_id)]
        if invalid:
            raise SchemaError("任务 ID 格式非法", errors=invalid)

        def prepare(base: str) -> tuple[dict[str, str | None], list[str], str]:
            tasks_prefix = self.tasks_dir.relative_to(self.root).as_posix()
            existing = {
                path.stem for name in self._tree_paths(base, tasks_prefix)
                if (path := Path(name)).parent.as_posix() == tasks_prefix
                and path.suffix == ".json" and ids.is_task_id(path.stem)
            }
            targets = sorted(existing) if delete_all else requested
            missing = [task_id for task_id in targets if task_id not in existing]
            if missing:
                raise TaskNotFound(f"任务单不存在: {', '.join(missing)}", task_ids=missing)
            paths = []
            for task_id in targets:
                paths.extend(
                    path.relative_to(self.root).as_posix()
                    for path in (
                        self.task_path(task_id), self.event_dir(task_id),
                        self.contract_dir(task_id), self.artifact_dir(task_id),
                    )
                )
                paths.append(self._conversation_path(task_id))
            removals = {path: None for path in self._tree_paths(base, *paths)} if paths else {}
            message = f"handoff: 删除{'全部 ' if delete_all else ''}{len(targets)} 个任务"
            return removals, targets, message

        targets, sha = self._tree_transaction(prepare)
        for task_id in targets:
            lease = self.lease_path(task_id)
            if lease.is_file() or lease.is_symlink():
                lease.unlink()
        return {"deleted": targets, "count": len(targets), "store_commit": sha}

    # -- 校验 --------------------------------------------------------------
    def _validate(self, task: dict) -> None:
        errs = schema.errors_for("task", task)
        errs.extend(schema.semantic_errors(task, self.config, self.root))
        if errs:
            raise SchemaError(f"{task.get('id', '<no id>')}: 任务单校验失败（{len(errs)} 处）", errors=errs)

    # -- 写入 --------------------------------------------------------------
    def _rollback_create_commit(self, event_rel: str) -> None:
        """只撤回当前 HEAD 上、已确认未获远端接受的这一次创建。"""
        # _push 可能已因其他非快进做过 rebase。用创建事件而非旧 SHA 辨认 HEAD。
        if not self._blob_sha("HEAD", event_rel) or self._blob_sha("HEAD^", event_rel):
            raise GitError("无法确认当前提交是本次创建，未自动回滚")
        reset = git(self.root, "reset", "--keep", "HEAD^")
        if not reset.ok:
            raise GitError("撞号后回滚创建提交失败", stderr=clean(reset.stderr))

    def _validate_create_materials(self, task: dict, materials: list[Path]) -> None:
        """不提交整个目录后，引用的仓内材料必须已提交或在本次写入清单里。"""
        paths = {path.relative_to(self.root).as_posix() for path in materials}
        refs = []
        if task.get("contract"):
            refs.append(task["contract"]["path"])
        refs.extend(
            item["ref"] for item in (task.get("repro") or {}).get("attachments", [])
            if item["kind"] == "store_path"
        )
        refs.extend(
            check["expected_path"] for check in task["acceptance"]["checks"]
            if check["type"] == "openapi_diff"
        )
        missing = [ref for ref in sorted(set(refs) - paths) if not self._blob_sha("HEAD", ref)]
        if missing:
            raise SchemaError("任务引用了未提交的材料；请先提交，或使用 --contract / --attachment", errors=missing)

    @_serialized
    def create(
        self,
        task: dict,
        *,
        summary: str | None = None,
        actor: Actor | None = None,
        before_write: Callable[[dict], Callable[[], None] | None] | None = None,
        regenerate_id: Callable[[], str] | None = None,
        prepare: Callable[[dict, ExitStack], list[Path]] | None = None,
        split_exception: str | None = None,
    ) -> dict:
        """创建任务。prepare 可按候选 ID 准备附件，并登记失败时的清理动作。"""
        actor = actor or self.actor
        candidate = task["id"]
        if not ids.is_task_id(candidate):
            raise SchemaError(f"任务 ID 格式非法: {candidate!r}")
        stamp = iso()
        for attempt in range(_TASK_ID_MAX_ATTEMPTS + 1):
            try:
                self.sync()
                if self.task_path(candidate).exists():
                    raise _CreateIDCollision(f"任务已存在: {candidate}", task_id=candidate)
                prepared = json.loads(json.dumps(task))  # 换号从原始模板重建，不沿用已展开的路径
                prepared["id"] = candidate
                prepared.setdefault("schema_version", 1)
                prepared["revision"] = 1
                prepared.setdefault("created_at", stamp)
                prepared["updated_at"] = stamp

                with ExitStack() as undo:
                    materials = prepare(prepared, undo) if prepare else []
                    self._validate(prepared)
                    self._validate_create_materials(prepared, materials)
                    reason = None
                    if split_exception:
                        reason = clean(redact_task_secrets(
                            split_exception, self.config, prepared, include_agent_secrets=True,
                        ), 500)
                    event = self._build_event(
                        prepared,
                        event_type="task.created",
                        actor=actor,
                        summary=summary or f"创建任务：{prepared['title']}",
                        from_status=None,
                        to_status=prepared["status"],
                        metadata={"target_repo": prepared["target"]["repo"], "split_exception": reason},
                    )
                    if before_write is not None:
                        cleanup = before_write(prepared)
                        if cleanup is not None:
                            undo.callback(cleanup)

                    task_path = self.task_path(candidate)
                    event_path = self.event_dir(candidate) / f"{event['event_id']}.json"
                    event_rel = event_path.relative_to(self.root).as_posix()
                    self._atomic_write(task_path, prepared)
                    undo.callback(task_path.unlink, missing_ok=True)
                    self._write_event(event)
                    undo.callback(event_path.unlink, missing_ok=True)
                    paths = [task_path, event_path, *materials]
                    try:
                        sha = self._commit(f"handoff({candidate}): 创建任务单 r1", paths=paths)
                    except GitError:
                        # 只还原本次 add 的索引项，ExitStack 再清理实际写入的文件。
                        git(self.root, "reset", "-q", "HEAD", "--", *(
                            f":(literal){p.relative_to(self.root).as_posix()}" for p in paths
                        ))
                        raise
                    try:
                        self._push(creating=(candidate, event_rel))
                    except _CreateIDCollision:
                        try:
                            self._rollback_create_commit(event_rel)
                        except GitError:
                            undo.pop_all()  # 未撤回提交，保留与之配套的本地记录
                            raise
                        raise
                    except BaseException:
                        # 普通网络故障不代表远端拒绝；保留提交和会话，后续 sync 可补推。
                        undo.pop_all()
                        raise
                    undo.pop_all()
                    if sha:
                        prepared["_commit"] = git_out(self.root, "log", "-1", "--format=%H", "--", event_rel)
                    return prepared
            except _CreateIDCollision as exc:
                if regenerate_id is None:
                    raise ConflictError(exc.message, task_id=candidate) from exc
                if attempt >= _TASK_ID_MAX_ATTEMPTS:
                    raise ConflictError(f"生成新任务 ID 连续撞号，已重试 {_TASK_ID_MAX_ATTEMPTS} 次") from exc
                candidate = regenerate_id()
                if not ids.is_task_id(candidate):
                    raise SchemaError(f"任务 ID 格式非法: {candidate!r}")
        raise AssertionError("unreachable")

    def _build_event(
        self,
        task: dict,
        *,
        event_type: str,
        actor: Actor,
        summary: str,
        from_status: str | None,
        to_status: str | None,
        metadata: dict | None = None,
        links: dict | None = None,
    ) -> dict:
        event = {
            "schema_version": 1,
            "event_id": ids.ulid(),
            "task_id": task["id"],
            "task_revision": task["revision"],
            "attempt": task["attempt"],
            "type": event_type,
            "actor": actor.as_dict(),
            "occurred_at": task["updated_at"],
            "correlation_id": self.correlation_id,
            "from_status": from_status,
            "to_status": to_status,
            "summary": clean(summary, 480),
            "metadata": redact_obj({k: v for k, v in (metadata or {}).items() if v is not None}),
            "links": {k: v for k, v in (links or {}).items() if v},
        }
        errs = schema.errors_for("event", event)
        if errs:
            raise SchemaError("事件校验失败", errors=errs)
        return event

    def _write_event(self, event: dict) -> None:
        path = self.event_dir(event["task_id"]) / f"{event['event_id']}.json"
        if path.exists():
            raise ConflictError(f"事件已存在，禁止覆盖: {path.name}")
        self._atomic_write(path, event)

    @_serialized
    def has_observation(self, task: dict, event_type: str, metadata: dict, *, actor_kind: str) -> bool:
        """Match an observation against the selected task attempt and revision."""
        for path in self.event_dir(task["id"]).glob("*.json"):
            try:
                event = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (
                isinstance(event, dict)
                and event.get("schema_version") == 1
                and event.get("type") == event_type
                and event.get("task_id") == task["id"]
                and event.get("attempt") == task["attempt"]
                and type(event.get("task_revision")) is int
                and 1 <= event["task_revision"] <= task["revision"]
                and event.get("metadata") == metadata
                and isinstance(event.get("actor"), dict)
                and event["actor"].get("kind") == actor_kind
            ):
                return True
        return False

    @_serialized
    def record_observation(
        self, task_id: str, *, event_type: str, summary: str, actor: Actor,
        metadata: dict, current: Callable[[dict], bool],
    ) -> bool:
        """Append an audit event for the current snapshot, without rewriting it.

        Observations cannot invalidate an in-flight verifier's optimistic lock or
        conflict with its task file during a rebase. Multiple observers may race
        to record the same fact; they never overwrite one another's events.
        """
        written = False
        for attempt in range(self.max_retries):
            try:
                self.sync()
                if not written:
                    task = self._read(task_id)
                    if not current(task) or self.has_observation(task, event_type, metadata, actor_kind=actor.kind):
                        return False
                    event = self._build_event(
                        task, event_type=event_type, actor=actor, summary=summary,
                        from_status=None, to_status=None, metadata=metadata,
                    )
                    event["occurred_at"] = iso()
                    self._write_event(event)
                    self._commit(f"handoff({task_id}): {summary}")
                    written = True
                self._push()
                return True
            except ConflictError:
                if attempt + 1 >= self.max_retries:
                    raise
        return False

    def _only_heartbeats_between(self, task: dict, from_revision: int) -> bool:
        """revision 从 `from_revision` 到当前之间，是不是只有心跳在写？

        心跳续租（`claim.heartbeat`）不改变任何业务事实，只是把租约往后推。它却
        和别的事件一样 +1 revision，于是严格比较 revision 会把「我这边还在跑」
        误判成「别人改了任务」。这里读事件历史来区分：区间内全是心跳 → 可以
        直接沿用最新 revision 继续写；只要夹了任何非心跳事件 → 仍然是真冲突。

        读不到事件历史时保守返回 False（按真冲突处理）：宁可让调用方重来一次，
        也不要在一个说不清的并发窗口里覆盖别人的写入。
        """
        try:
            directory = self.event_dir(task["id"])
            events = [
                json.loads(path.read_text(encoding="utf-8"))
                for path in directory.glob("*.json")
            ]
        except Exception:  # noqa: BLE001 - 读事件失败时按真冲突处理
            return False
        newer = [e for e in events if int(e.get("task_revision") or 0) > int(from_revision)]
        if not newer:
            return False
        return all(e.get("type") == "claim.heartbeat" for e in newer)

    @_serialized
    def _write(
        self,
        task_id: str,
        mutate: Callable[[dict], None],
        *,
        event_type: str,
        summary: str,
        actor: Actor | None = None,
        metadata: dict | None = None,
        links: dict | None = None,
        expected_revision: int | None = None,
    ) -> dict:
        actor = actor or self.actor
        last_error: Exception | None = None
        # 乐观锁：调用方给的 expected_revision 表达的是「我看到的状态是最新的」。
        #
        # 但 revision 是**整张任务单**的版本号，任何写入都会 +1——包括心跳续租
        # 这种与业务状态无关的写入。严格相等比较会把「心跳刚写过」和「别人改了
        # 状态」当成同一件事：worker 认领时读到 r2，心跳续租把它推到 r3，随后写
        # 失败状态就必然冲突；三次重试用的是同一个 r2，于是三次必然全失败，
        # 任务莫名停在 failed(internal)「写入冲突」。
        #
        # 判据因此改为「距上次读到的 revision 之间，除了心跳之外还有没有别的写入」：
        # 只放行纯心跳推进的 revision，任何其它写入（含状态变化）都照旧算真冲突。
        # 这样乐观锁语义不变——陈旧 revision 依然被拒——只是不再把心跳当成竞争。
        expected = expected_revision
        # 本次调用是否已经把「任务单 + 事件」写进了工作区/本地提交。写进去之后再
        # 撞并发（push 被拒），重试**只重推**，绝不能再跑一遍 mutate：那会把
        # revision 多加 1、再写一条重复事件，并且让 mutate 里的非幂等副作用
        # （通知入队、状态机跳转）执行两次。
        written = False
        written_changed = False
        for attempt in range(1, self.max_retries + 1):
            try:
                if written:
                    # 已落盘：只补齐「推到远端」这一步，任务单内容保持不动。
                    # 不再重跑 mutate，也不重复推进 revision / 写重复事件。
                    self._push()
                    return self._after_write(task, sha=task.get("_commit"), changed=written_changed)
                self.sync()
                task = self._read(task_id)
                if expected is not None and task["revision"] != expected:
                    if not self._only_heartbeats_between(task, expected):
                        # 真冲突：区间内夹了心跳以外的写入。这条必须**穿透**重试
                        # 循环——否则下一轮 expected=None 就会把别人的写入覆盖掉，
                        # 乐观锁等于失效。所以用专用子类标记它不可重试。
                        raise _FatalConflict(
                            f"{task_id}: revision 冲突（本地期望 {expected}，仓库实际 {task['revision']}）",
                            task_id=task_id,
                            expected=expected,
                            actual=task["revision"],
                        )
                prev_status = task["status"]
                base_revision = task["revision"]
                mutate(task)
                task["revision"] = base_revision + 1
                task["updated_at"] = iso()
                self._validate(task)
                changed = task["status"] != prev_status
                event = self._build_event(
                    task,
                    event_type=event_type,
                    actor=actor,
                    summary=summary,
                    from_status=prev_status if changed else None,
                    to_status=task["status"] if changed else None,
                    metadata=metadata,
                    links=links,
                )
                self._atomic_write(self.task_path(task_id), task)
                self._write_event(event)
                sha = self._commit(f"handoff({task_id}): {summary} (r{task['revision']})")
                written = True
                written_changed = changed
                if sha:
                    task["_commit"] = sha
                self._push()
                return self._after_write(task, sha=sha, changed=changed)
            except _FatalConflict:
                # 不可重试：区间内有心跳以外的写入，重试只会覆盖别人的改动
                raise
            except ConflictError as exc:
                last_error = exc
                if attempt >= self.max_retries:
                    break
                # 走到这里的只有「纯心跳推进了 revision」或「push 非快进」：
                # 下一轮以最新 revision 为基准重写，mutate 的状态机校验照旧把关。
                expected = None
                continue
        raise ConflictError(
            f"{task_id}: 写入冲突，已重试 {self.max_retries} 次，停止自动覆盖",
            task_id=task_id,
            detail=str(last_error) if last_error else "",
        )

    @_serialized
    def _state_cas(
        self, task_id: str, mutate: Callable[[dict], None], *, expected_revision: int,
        event_type: str, summary: str, guard_restart: bool, actor: Actor | None = None,
        metadata: dict | None = None, links: dict | None = None,
    ) -> dict:
        """Update state and its audit event via the fast-forward-only branch CAS."""
        from .conversation import ConversationStore

        conversations = ConversationStore(self)

        def prepare(base: str):
            task = conversations._task_at(task_id, base)
            if task["revision"] != expected_revision:
                raise ConflictError(
                    f"{task_id}: revision 冲突（本地期望 {expected_revision}，仓库实际 {task['revision']}）",
                    task_id=task_id, expected=expected_revision, actual=task["revision"],
                )
            if guard_restart:
                if task.get("conversation_origin"):
                    raise LeaseError("会话变更派生的交付任务禁止重新执行", task_id=task_id)
                conversations._guard_task_restart(task, base)
                if not self.push_enabled and self.has_remote():
                    # No-push callers edit a local ref; honor reservations visible on
                    # the most recently fetched shared ref as well as local state.
                    remote_ref = f"refs/remotes/{self.config.store.remote}/{self.branch}"
                    remote_base = git_out(self.root, "rev-parse", "--verify", remote_ref)
                    if remote_base != base:
                        conversations._guard_task_restart(task, remote_base)
            old_status = task["status"]
            mutate(task)
            task["revision"] += 1
            task["updated_at"] = iso()
            self._validate(task)
            changed = task["status"] != old_status
            event = self._build_event(
                task, event_type=event_type, actor=actor or self.actor, summary=summary,
                from_status=old_status if changed else None, to_status=task["status"] if changed else None,
                metadata=metadata, links=links,
            )
            task_path = self.task_path(task_id)
            event_path = self.event_dir(task_id) / f"{event['event_id']}.json"
            updates = {
                path.relative_to(self.root).as_posix(): json.dumps(row, ensure_ascii=False, indent=2) + "\n"
                for path, row in ((task_path, task), (event_path, event))
            }
            return updates, (task, changed), f"handoff({task_id}): {summary} (r{task['revision']})"

        (task, changed), sha = self._tree_transaction(prepare)
        if sha:
            task["_commit"] = sha
        return self._after_write(task, sha=sha, changed=changed)

    def _restart_write(
        self, task_id: str, mutate: Callable[[dict], None], *, expected_revision: int,
        event_type: str, summary: str, actor: Actor | None = None,
        metadata: dict | None = None, links: dict | None = None,
    ) -> dict:
        """Race ordinary restarts against change approval on the same branch CAS."""
        return self._state_cas(
            task_id, mutate, expected_revision=expected_revision, event_type=event_type,
            summary=summary, actor=actor, metadata=metadata, links=links, guard_restart=True,
        )

    def _after_write(self, task: dict, *, sha: str | None, changed: bool) -> dict:
        """写入落盘之后统一收尾：终态通知。

        任务进入 verified/failed 就回程通知前端。不以「git push 是否开启」或
        「本次是否有提交」为前置条件——要不要 push 和要不要告诉前端任务完成
        是两件事，通知本就有独立 outbox + 重试。store_commit 用本次落盘 sha，
        没有新提交时从 git 历史反查。
        """
        if changed and task["status"] in ("verified", "failed"):
            from . import notification

            commit = sha or self.task_commit(task["id"])
            notification_result = notification.emit_task_completed(
                self.root,
                self.config.notifications,
                task,
                commit,
            )
            task["_completion_notification"] = notification_result
            if notification_result.get("status") in ("disabled", "error"):
                # 不再静默：通知入队失败要留痕，供巡检/人工发现。
                logger.warning(
                    "任务 %s 完成通知入队失败: %s",
                    task["id"],
                    notification_result,
                )
        return task

    # -- 语义化操作 --------------------------------------------------------
    def transition(
        self,
        task_id: str,
        to_status: str,
        *,
        expected_revision: int,
        summary: str,
        actor: Actor | None = None,
        mutate: Callable[[dict], None] | None = None,
        event_type: str = "task.status_changed",
        metadata: dict | None = None,
        links: dict | None = None,
    ) -> dict:
        def apply(task: dict) -> None:
            state.assert_transition(task["status"], to_status, task_id)
            task["status"] = to_status
            if to_status == "open" and task.get("claim"):
                # 重新入队（failed→open 等）必须清掉上一轮残留的租约。
                # worker 失败只写 failed、claim 留着（租约可能被心跳续到一小时后）；
                # 不清的话任务虽是 open，claim() 却按"租约未过期"拒绝认领，
                # 任务假性可领、实际永远跑不起来（ho-20261228-Z1J1277Z attempt 5）。
                task["claim"] = None
            if mutate:
                mutate(task)

        writer = self._restart_write if to_status == "open" else self._write
        return writer(
            task_id,
            apply,
            event_type=event_type,
            summary=summary,
            actor=actor,
            metadata=metadata,
            links=links,
            expected_revision=expected_revision,
        )

    def revert_auto_frontend_acceptance(
        self,
        task_id: str,
        *,
        expected_revision: int,
        reason: str,
        actor: Actor | None = None,
    ) -> dict:
        """更正：把机器自动签署的 frontend_accepted 恢复为 verified。

        正常状态机不允许 frontend_accepted → verified（见 state.ALLOWED 与测试）。
        这里只对「最近一次 frontend.accepted 事件的 summary 是自动验收」的记录做
        更正，不改正常前端验收的不可回退语义。用于撤回 auto_accept 误签的终态。
        """
        current = self._read(task_id)
        if current["status"] != "frontend_accepted":
            raise ConflictError(
                f"{task_id}: 只有 frontend_accepted 才能撤回自动验收（当前 {current['status']}）",
                task_id=task_id,
            )
        accepted = []
        for path in sorted(self.event_dir(task_id).glob("*.json")):
            try:
                event = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (
                event.get("to_status") == "frontend_accepted"
                and event.get("attempt") == current.get("attempt")
            ):
                accepted.append(event)
        latest = accepted[-1] if accepted else {}
        if "自动验收" not in str(latest.get("summary") or ""):
            raise ConflictError(
                f"{task_id}: 只能撤回机器自动签署的前端验收（最近一次验收不是自动验收）",
                task_id=task_id,
            )

        def apply(task: dict) -> None:
            if task["status"] != "frontend_accepted":
                raise ConflictError(
                    f"{task_id}: 状态已变化（当前 {task['status']}），撤回自动验收中止",
                    task_id=task_id,
                )
            task["status"] = "verified"

        return self._write(
            task_id,
            apply,
            event_type="audit.correction_recorded",
            summary=reason,
            actor=actor,
            expected_revision=expected_revision,
        )

    def request_reverify(
        self,
        task_id: str,
        *,
        expected_revision: int,
        reason: str,
        actor: Actor | None = None,
        required_secrets: list[dict] | None = None,
    ) -> dict:
        """保留已合并产物，只清除验收结果并回到 deployed。"""

        def apply(task: dict) -> None:
            state.assert_reverify_transition(task, task_id)
            if not task.get("deployment", {}).get("target_sha") or not task["deployment"].get("observed_sha"):
                raise SchemaError(f"{task_id}: 缺少 target_sha/observed_sha，不能重新验收")
            if task["status"] == "verified":
                state.assert_transition("verified", "deployed", task_id)
            task["status"] = "deployed"
            task["failure"] = None
            task["claim"] = None
            task["result"]["checks"] = []
            task["result"].pop("verification_outcome", None)
            if required_secrets:
                task["required_secrets"] = [dict(item) for item in required_secrets]
            elif required_secrets is not None:
                task.pop("required_secrets", None)
            task["deployment"]["status"] = "deployed"
            task["deployment"]["error"] = None
            task["deployment"]["updated_at"] = iso()

        return self._write(
            task_id,
            apply,
            event_type="verification.retry_requested",
            summary=f"重新验收：{clean(reason, 320)}",
            actor=actor,
            metadata={"reason": reason},
            expected_revision=expected_revision,
        )

    def update(
        self,
        task_id: str,
        *,
        expected_revision: int,
        mutate: Callable[[dict], None],
        event_type: str,
        summary: str,
        actor: Actor | None = None,
        metadata: dict | None = None,
        links: dict | None = None,
    ) -> dict:
        return self._write(
            task_id,
            mutate,
            event_type=event_type,
            summary=summary,
            actor=actor,
            metadata=metadata,
            links=links,
            expected_revision=expected_revision,
        )

    def claim(
        self,
        task_id: str,
        *,
        worker_id: str,
        lease_seconds: int = 3600,
        actor: Actor | None = None,
        base_sha: str | None = None,
        conversation_claim_id: str | None = None,
    ) -> dict:
        task = self.get(task_id)
        if task.get("conversation_origin") or conversation_claim_id is not None:
            if not task.get("conversation_origin") or conversation_claim_id is None:
                raise LeaseError("变更交付任务只能由原会话授权认领", task_id=task_id)
            from .conversation import ConversationStore

            return ConversationStore(self).claim_delivery_task(
                task_id, worker_id=worker_id, claim_id=conversation_claim_id,
                base_sha=base_sha, lease_seconds=lease_seconds, actor=actor,
            )
        scope_refresh = self._refresh_scope_from_template(task)

        def apply(t: dict) -> None:
            claim = t.get("claim") or {}
            if claim and not self._lease_expired(t):
                raise LeaseError(
                    f"{task_id}: 已被 {claim['worker_id']} 持有，租约未过期",
                    task_id=task_id, worker_id=claim["worker_id"],
                )
            src = t["status"]
            if src in state.CLAIMED_STATES:
                # 租约已过期：先把上一个 attempt 释放回 open，再认领
                t["status"] = "open"
                src = "open"
            state.assert_transition(src, "claimed", task_id)
            if not t["target"].get("base_sha"):
                if not base_sha:
                    raise SchemaError(f"{task_id}: 认领前必须由 worker 固定 target.base_sha")
                t["target"]["base_sha"] = base_sha
            t["status"] = "claimed"
            t["attempt"] = int(t.get("attempt", 0)) + 1
            if t.get("result"):
                t["result"].pop("report", None)
                t["result"].pop("verification_outcome", None)
            t["claim"] = {
                "worker_id": worker_id,
                "claimed_at": iso(),
                "lease_expires_at": _future(lease_seconds),
                "heartbeat_at": iso(),
            }
            t["failure"] = None
            if scope_refresh is not None:
                t["scope"] = scope_refresh[0]

        summary = f"{worker_id} 认领任务（attempt {int(task.get('attempt', 0)) + 1}）"
        metadata = {
            "worker_id": worker_id,
            "lease_seconds": lease_seconds,
            "base_ref": task["target"]["base_ref"],
            "base_sha": task["target"].get("base_sha") or base_sha,
        }
        if scope_refresh is not None:
            fresh, refresh_profile = scope_refresh
            old_allowed = set((task.get("scope") or {}).get("allowed_paths") or [])
            new_allowed = set(fresh["allowed_paths"])
            added = sorted(new_allowed - old_allowed)
            removed = sorted(old_allowed - new_allowed)
            # 事件 metadata 只允许标量值（event.schema.json），这里平铺成字符串。
            metadata["scope_refreshed_profile"] = refresh_profile
            metadata["scope_refreshed_added"] = clean(", ".join(added), 1500)
            metadata["scope_refreshed_removed"] = clean(", ".join(removed), 1500)
            summary += f"；scope 按模板刷新（+{len(added)}/-{len(removed)} 条 glob）"

        return self._state_cas(
            task_id,
            apply,
            event_type="claim.acquired",
            summary=summary,
            actor=actor or Actor("worker", worker_id),
            metadata=metadata,
            expected_revision=task["revision"],
            guard_restart=True,
        )

    def _refresh_scope_from_template(self, task: dict) -> tuple[dict, str] | None:
        """认领时把固化的 scope 对齐到目标仓模板的当前值；没有变化返回 None。

        任务创建时固化的是当时模板的快照。模板是后端仓拥有者维护的活配置：
        发现漏了目录（test/**、middleware/**、migrations/**…）会去补，但存量
        任务还拿着旧快照——重新入队照样被 gate 拒绝，只能作废重发。2026-12-17
        前后的 test/testutil、middleware 事故都是这个形态，每个任务要人手工
        重发一遍。认领是一轮新执行的起点，这时对齐到模板当前值，模板修复就
        能传导到所有存量任务；增删都会记进认领事件的 metadata，可追溯。

        scope 归属的 profile 名没有落库，这里用「最小超集」反推：模板通常只
        会补目录（膨胀）而不删，冻结 allowed_paths 的最小超集 profile 最可能
        就是它的来源；并列或没有任何超集时保持固化值不动——宁可沿用旧边界，
        也不猜错方向。
        """
        scope = task.get("scope") or {}
        repo = self.config.repositories.get((task.get("target") or {}).get("repo"))
        if repo is None or repo.scope is None:
            return None
        profile_name = self._infer_scope_profile(repo, list(scope.get("allowed_paths") or []))
        if profile_name is None:
            return None
        try:
            fresh = resolve_scope(
                repo,
                profile_name=profile_name,
                out_of_scope=list(scope.get("out_of_scope") or []),
            )
        except SchemaError:
            return None
        if list(scope.get("allowed_paths") or []) == list(fresh["allowed_paths"]) and list(
            scope.get("forbidden_paths") or []
        ) == list(fresh["forbidden_paths"]):
            return None
        return fresh, profile_name

    @staticmethod
    def _infer_scope_profile(repo, frozen_allowed: list[str]) -> str | None:
        frozen = {p for p in frozen_allowed if p}
        if not frozen:
            return None
        candidates = []
        for name, profile in repo.scope.profiles.items():
            allowed = set(profile.allowed_paths)
            if frozen <= allowed:
                candidates.append((len(allowed - frozen), len(allowed), name))
        if not candidates:
            return None
        candidates.sort()
        if len(candidates) >= 2 and (candidates[0][0], candidates[0][1]) == (
            candidates[1][0],
            candidates[1][1],
        ):
            return None
        return candidates[0][2]

    def _lease_expired(self, task: dict) -> bool:
        claim = task.get("claim") or {}
        lease = claim.get("lease_expires_at")
        if not lease:
            return True
        return parse(lease) <= now()

    def still_owner(self, task_id: str, *, worker_id: str, attempt: int, sync: bool = True) -> bool:
        task = self.get(task_id, sync=sync)
        claim = task.get("claim") or {}
        return (
            claim.get("worker_id") == worker_id
            and task.get("attempt") == attempt
            and task["status"] in state.CLAIMED_STATES
            and not self._lease_expired(task)
        )

    def heartbeat(self, task_id: str, *, worker_id: str, attempt: int, lease_seconds: int = 3600) -> dict:
        """轻量心跳：只写本地运行态，不进 Git。"""
        task = self.get(task_id, sync=False)
        claim = task.get("claim") or {}
        if claim.get("worker_id") != worker_id or task.get("attempt") != attempt:
            raise LeaseError(f"{task_id}: 租约不再属于 {worker_id}（attempt {attempt}）", task_id=task_id)
        payload = {
            "task_id": task_id,
            "worker_id": worker_id,
            "attempt": attempt,
            "heartbeat_at": iso(),
            "lease_expires_at": _future(lease_seconds),
        }
        self._atomic_write(self.lease_path(task_id), payload)
        return payload

    def renew_lease(self, task_id: str, *, worker_id: str, attempt: int, lease_seconds: int = 3600) -> dict:
        """把租约延长持久化进 Git。频率低，走正常事务。"""
        task = self.get(task_id)

        def apply(t: dict) -> None:
            if (
                t["status"] not in state.CLAIMED_STATES
                or (t.get("claim") or {}).get("worker_id") != worker_id
                or t.get("attempt") != attempt
            ):
                raise LeaseError(f"{task_id}: 租约不再属于 {worker_id}", task_id=task_id)
            t["claim"]["heartbeat_at"] = iso()
            t["claim"]["lease_expires_at"] = _future(lease_seconds)

        return self._state_cas(
            task_id,
            apply,
            event_type="claim.heartbeat",
            summary=f"{worker_id} 续租至 {_future(lease_seconds)}",
            actor=Actor("worker", worker_id),
            expected_revision=task["revision"],
            guard_restart=False,
        )

    def expire_lease(self, task_id: str, *, actor: Actor = SYSTEM) -> dict:
        task = self.get(task_id)

        def apply(t: dict) -> None:
            if t["status"] not in state.CLAIMED_STATES or not self._lease_expired(t):
                raise LeaseError(f"{task_id}: 没有可回收的过期租约", task_id=task_id)
            state.assert_transition(t["status"], "open", task_id)
            t["status"] = "open"
            t["claim"] = None

        return self._state_cas(
            task_id,
            apply,
            event_type="claim.expired",
            summary="租约过期，任务重新入队",
            actor=actor,
            expected_revision=task["revision"],
            guard_restart=False,
        )

    def expire_stale(self, *, actor: Actor = SYSTEM) -> list[str]:
        """把租约过期的任务重新入队。崩溃的 worker 不会永久占住任务。"""
        expired: list[str] = []
        for task in self.list_tasks(status=list(state.CLAIMED_STATES)):
            if not self._lease_expired(task):
                continue
            try:
                self.expire_lease(task["id"], actor=actor)
                expired.append(task["id"])
            except HandoffError:
                continue
        return expired

    def release_lease(
        self,
        task_id: str,
        *,
        actor: Actor,
        reason: str,
        expected_revision: int | None = None,
        sync: bool = True,
    ) -> dict:
        task = self.get(task_id, sync=sync)
        # 幂等：任务已是 open 且没有租约，就没有任何可释放的东西。
        # 之前这里对 open→open 直接 assert_transition 报"状态没有变化"，
        # 面板执行前的 _release_stale_claim 吞掉该错误后，attempt 残留的
        # 未过期租约（worker 心跳续到 1 小时后）就一直占着任务，
        # 之后每次 claim 都撞 lease_lost（ho-20261228-Z1J1277Z attempt 5）。
        if not task.get("claim") and task["status"] == "open":
            if expected_revision is not None and task["revision"] != expected_revision:
                raise ConflictError(
                    f"{task_id}: revision 冲突（本地期望 {expected_revision}，仓库实际 {task['revision']}）",
                    task_id=task_id, expected=expected_revision, actual=task["revision"],
                )
            return task

        def apply(t: dict) -> None:
            if t["status"] != "open":
                state.assert_transition(t["status"], "open", task_id)
            # open→open 允许：这次调用的目的是清残留租约，不是改状态
            t["status"] = "open"
            t["claim"] = None

        writer = self._write if task["status"] in state.CLAIMED_STATES | {"open"} else self._restart_write
        return writer(
            task_id,
            apply,
            event_type="claim.released",
            summary=f"释放租约：{reason}",
            actor=actor,
            expected_revision=expected_revision if expected_revision is not None else task["revision"],
        )

    def requeue_auto_retry(
        self, task_id: str, *, expected_revision: int, actor: Actor, current: datetime | None = None,
    ) -> dict:
        """Consume one scheduled retry on the same CAS that reopens the task."""
        metadata: dict = {}

        def apply(task: dict) -> None:
            failure = task.get("failure") or {}
            retry_at = failure.get("retry_at")
            if (
                task["status"] != "failed" or failure.get("retryable") is not True
                or not retry_at or parse(retry_at) > (current or now())
            ):
                raise ConflictError(f"{task_id}: 任务没有到期的自动重试", task_id=task_id)
            state.assert_transition(task["status"], "open", task_id)
            task["status"] = "open"
            task["claim"] = None
            # Existing readers allow event metadata; do not leave a failure on
            # the next running snapshot or require a new task schema.
            metadata["auto_retry_count"] = int(failure.get("retry_count") or 0) + 1

        return self._restart_write(
            task_id, apply, expected_revision=expected_revision,
            event_type="task.status_changed", summary="额度/服务恢复，自动重试重新入队",
            actor=actor, metadata=metadata,
        )

    @_serialized
    def auto_retry_count(self, task: dict) -> int:
        """Return the consumed retry budget for this snapshot's execution chain."""
        latest_revision, count = 0, 0
        for path in self.event_dir(task["id"]).glob("*.json"):
            if path.name.startswith("."):
                continue  # Don't consume a budget from an abandoned atomic-write staging file.
            try:
                event = _load_json_text(path.read_text(encoding="utf-8")) or {}
            except (OSError, UnicodeError):
                continue
            revision = event.get("task_revision")
            if (
                event.get("task_id") != task["id"] or type(revision) is not int
                or not latest_revision < revision <= task["revision"]
            ):
                continue
            # Lease expiry recovers an interrupted run, not a new retry budget.
            # Explicit requeue/release or direct claim from failed resets it.
            if event.get("to_status") == "open" and event.get("type") != "claim.expired":
                details = event.get("metadata") or {}
                recorded = details.get("auto_retry_count") if isinstance(details, dict) else None
                latest_revision, count = revision, recorded if type(recorded) is int and recorded > 0 else 0
            elif event.get("type") == "claim.acquired" and event.get("from_status") == "failed":
                latest_revision, count = revision, 0
        return count

    def fail(
        self,
        task_id: str,
        *,
        stage: str,
        message: str,
        actor: Actor | None = None,
        check_id: str | None = None,
        observed_sha: str | None = None,
        expected_revision: int | None = None,
        notes: str | None = None,
        event_type: str = "task.status_changed",
        retry: dict | None = None,
        report: dict | None = None,
    ) -> dict:
        task = self.get(task_id, sync=False)
        limit = 4000

        def apply(t: dict) -> None:
            state.assert_transition(t["status"], "failed", task_id)
            t["status"] = "failed"
            failure = {
                "stage": stage,
                "message": clean(message, limit),
                "check_id": check_id,
                "observed_sha": observed_sha,
                "at": iso(),
            }
            # 可重试的失败（额度/限流/服务端故障）记下重试时刻，后台线程到点把它
            # 放回 open。不可重试或已超上限时 retryable=False，任务就停在 failed
            # 等人处理——这两种结局都必须能从任务单上直接看出来。
            if retry is not None:
                failure["retryable"] = bool(retry.get("retryable"))
                at = retry.get("retry_at")
                failure["retry_at"] = iso(at) if at is not None else None
                failure["retry_count"] = max(0, int(retry.get("retry_count") or 0))
            t["failure"] = failure
            if notes:
                t["result"]["notes"] = clean(notes, limit)
            # 执行器整体失败/输出不合规，但本轮确实产出了有效共享报告时，
            # 仍按当前 attempt 保存。这样「交接仓里已有报告」就能直接用于验收，
            # 不会因为 JSON 其它字段不合格而被整份丢弃（没有报告则保持 None）。
            if report is not None:
                t["result"]["report"] = report

        return self._write(
            task_id,
            apply,
            event_type=event_type,
            summary=f"失败（{stage}）：{clean(message, 120)}",
            actor=actor or self.actor,
            metadata={"stage": stage, "check_id": check_id},
            expected_revision=expected_revision if expected_revision is not None else task["revision"],
        )

    # -- 附件 --------------------------------------------------------------
    def contract_dir(self, task_id: str) -> Path:
        return self.root / self.config.store.contracts_dir / task_id

    def artifact_dir(self, task_id: str) -> Path:
        return self.root / self.config.store.artifacts_dir / task_id


def _future(seconds: float) -> str:
    from datetime import timedelta

    return iso(now() + timedelta(seconds=seconds))
