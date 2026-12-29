"""隔离工作区。

worker 只用专用 clone + 每次 attempt 独立 worktree。
永不复用开发者的日常 clone，永不覆盖已推送分支。
"""

from __future__ import annotations

import codecs
import os
import re
import shutil
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .config import RepoConfig
from .errors import ExecutionError, GateError, GitError, HandoffError
from .gitcmd import git, git_out
from .sanitize import clean

#: 同一个仓库缓存（cache clone）上的 git 写操作必须串行。
#:
#: git 的 `worktree add` / `fetch` 都写 `$GIT_DIR` 下的元数据（`worktrees/`、
#: `refs/`、`packed-refs`、`index.lock`），两个进程同时对同一个 clone 做这些事
#: 会撞 `index.lock exists` 或写坏 `worktrees/` 目录——而面板并行执行时，每个
#: attempt 都是同一个 cache 上的一个 worktree。锁按 cache 绝对路径分，跨 Worker
#: 实例共享（同一进程内的线程），进程间的那份竞争交给 git 自己的重试与下面的
#: 退化处理。
_CACHE_LOCKS: dict[str, threading.RLock] = {}
_CACHE_LOCKS_GUARD = threading.Lock()

#: 撞上 git 的瞬时锁冲突时重试几次；每次等一会儿。
_LOCK_RETRIES = 8
_LOCK_RETRY_SLEEP = 0.5

_LOCK_ERROR_MARKERS = (
    "index.lock",
    "cannot lock ref",
    "unable to create",
    "another git process",
    "fatal: Unable to create",
)


def _cache_lock(cache: Path) -> threading.RLock:
    """按 cache 绝对路径取一把可重入锁（prepare 内部可能再调 remove）。"""
    key = os.path.normcase(str(cache.resolve() if cache.exists() else cache))
    with _CACHE_LOCKS_GUARD:
        lock = _CACHE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _CACHE_LOCKS[key] = lock
        return lock


def _looks_like_lock_conflict(result) -> bool:
    text = f"{getattr(result, 'stderr', '') or ''}{getattr(result, 'stdout', '') or ''}"
    return any(marker.lower() in text.lower() for marker in _LOCK_ERROR_MARKERS)

_SECRET_MARKERS = [
    re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(rb"\bgh[pousr]_[A-Za-z0-9]{16,}"),
    re.compile(rb"\bsk-[A-Za-z0-9]{20,}"),
    re.compile(rb"\bAKIA[0-9A-Z]{16}\b"),
]


def _git_reported_error(stderr: str) -> bool:
    """git 是否在 stderr 里报了错。

    `git hash-object` 遇到非 required 的 clean filter 失败时不会以非零退出，
    而是打 `error:` 后拿回退内容继续算哈希；这种结果不能当作「Git 实际入库
    尺寸」来放宽超限判断。CRLF 转换的 `warning:` 是正常输出，不算失败。
    """
    for line in (stderr or "").splitlines():
        if line.lstrip().lower().startswith(("error:", "fatal:")):
            return True
    return False


def _stored_blob_size(cwd: Path, relative: str) -> int | None:
    """返回工作区文件按 Git 规则实际入库的 blob 字节数，算不出来返回 None。

    `hash-object --path` 与 `git add` 走同一条 clean 过滤链（core.autocrlf、
    .gitattributes 的 text/eol、自定义 clean filter），所以工作区的 CRLF 膨胀
    不计入提交尺寸；`cat-file -s` 只取对象大小，不读出也不解码整份内容。

    任何不可信情况（命令失败、filter 报错、输出不是对象 id）都返回 None，由
    调用方退回磁盘 raw 尺寸（fail closed）。
    """
    rel = Path(relative).as_posix()
    try:
        hashed = git(cwd, "hash-object", "-w", f"--path={rel}", "--", rel)
        if not hashed.ok or _git_reported_error(hashed.stderr):
            return None
        sha = hashed.stdout.strip()
        if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", sha):
            return None
        sized = git(cwd, "cat-file", "-s", sha)
        if not sized.ok or _git_reported_error(sized.stderr):
            return None
        size = int(sized.stdout.strip())
    except (GitError, OSError, ValueError):
        return None
    return size if size >= 0 else None


@dataclass
class Change:
    status: str
    path: str

    @property
    def is_delete(self) -> bool:
        return self.status.startswith("D")


def branch_name(task_id: str, attempt: int, prefix: str = "codex") -> str:
    return f"{prefix}/{task_id}/attempt-{attempt}"


def push_direct_commit(path: Path, branch: str, head_sha: str, base_sha: str, *, timeout: float = 600) -> None:
    """Publish exactly one task commit, only onto its already-published parent."""
    full_sha = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
    ref = f"refs/heads/{branch}"
    if not (full_sha.fullmatch(head_sha) and full_sha.fullmatch(base_sha)) or not git(path, "check-ref-format", ref).ok:
        raise GateError("直接目录没有可验证的提交 SHA 或目标分支，请人工推送")
    parents = git_out(path, "rev-list", "--parents", "-n", "1", head_sha).split()
    if parents != [head_sha, base_sha]:
        raise GateError("自动推送只允许发送基于初始 HEAD 的单个任务提交，请人工核对")
    remote = git(path, "ls-remote", "--refs", "origin", ref, timeout=timeout, check=True)
    refs = [line.split() for line in remote.stdout.splitlines() if line.strip()]
    if refs == [[head_sha, ref]]:
        return  # Acknowledgement lost after a previous push.
    if refs != [[base_sha, ref]]:
        raise GateError("origin 目标分支不在任务提交的父版本；不会推送本地已有或未对齐的改动，请人工核对")
    # The exact parent check above makes this lease-protected update fast-forward only.
    # Push the recorded OID, not the mutable local branch (which can advance in parallel).
    git(path, "push", "--no-follow-tags", "--recurse-submodules=no",
        f"--force-with-lease={ref}:{base_sha}", "origin", f"{head_sha}:{ref}",
        timeout=timeout, check=True)


class Workspace:
    def __init__(
        self,
        repo: RepoConfig,
        root: Path,
        task_id: str,
        attempt: int,
        *,
        prefix: str = "codex",
        direct: str | Path | None = None,
        reuse: str | Path | None = None,
        seed_local_config: bool = True,
    ):
        self.repo = repo
        self.root = Path(root)
        self.task_id = task_id
        self.attempt = attempt
        self.prefix = prefix
        self.branch = branch_name(task_id, attempt, prefix)
        self.cache = repo.cache_path(self.root)
        self.path = self.root / ".handoff-run" / "worktrees" / task_id / f"attempt-{attempt}"
        # 面板指定的「项目目录」：跳过隔离 worktree，直接在这个目录干活
        self.direct = Path(direct).expanduser().resolve() if direct else None
        # 复用上一轮的隔离 worktree：续跑时不能开新副本，否则 agent 记得改过、
        # 文件却全是原始的。与 direct 互斥，direct 优先。
        self.reuse = Path(reuse).expanduser().resolve() if reuse else None
        self.seed_local_config = seed_local_config
        self.direct_base: str | None = None
        self.direct_branch: str | None = None

    # -- 准备 --------------------------------------------------------------
    def _ensure_cache(self) -> None:
        """保证 cache clone 存在且是最新的；并发执行时对同一 cache 串行。"""
        with _cache_lock(self.cache):
            if (self.cache / ".git").exists() or (self.cache / "HEAD").exists():
                fetch = self._git_cached(self.cache, "fetch", "--prune", "origin", timeout=600)
                if not fetch.ok:
                    raise GitError("仓库缓存 fetch 失败", stderr=clean(fetch.stderr), returncode=fetch.returncode)
                return
            self.cache.parent.mkdir(parents=True, exist_ok=True)
            clone = git(self.root, "clone", "--no-checkout", "--quiet", self.repo.remote_url, str(self.cache), timeout=1800)
            if not clone.ok:
                raise GitError(
                    f"clone 仓库失败: {self.repo.remote_url}",
                    stderr=clean(clone.stderr),
                    returncode=clone.returncode,
                )

    @staticmethod
    def _git_cached(cwd: Path, *args: str, timeout: float = 600):
        """在共享 cache 里跑 git，撞上瞬时锁冲突时退避重试。

        另一个 attempt 正在 `worktree add` 时，`fetch` 可能撞上
        `cannot lock ref` / `index.lock` —— 那是瞬间的，重试就能过；重试完还不行
        才把错误抛给调用方（绝不静默跳过：跳过会让新 worktree 落后于远端）。
        """
        result = None
        for attempt in range(_LOCK_RETRIES):
            result = git(cwd, *args, timeout=timeout)
            if result.ok or not _looks_like_lock_conflict(result):
                return result
            time.sleep(_LOCK_RETRY_SLEEP * (attempt + 1))
        return result

    def _ensure_commit(self, sha: str) -> None:
        with _cache_lock(self.cache):
            if git(self.cache, "cat-file", "-e", f"{sha}^{{commit}}").ok:
                return
            # 基线可能是较新的提交，单独取一次
            self._git_cached(self.cache, "fetch", "origin", sha, timeout=300)
            if not git(self.cache, "cat-file", "-e", f"{sha}^{{commit}}").ok:
                raise ExecutionError(f"基线提交 {sha} 在仓库 {self.repo.id} 中不可达")

    @staticmethod
    def _local_config_path(root: Path, name: str) -> Path:
        path = root
        for part in name.split("/"):
            path /= part
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ExecutionError(f"worktree 配置不允许经过链接：{name}")
        return path

    def _seed_local_config(self) -> None:
        spec = self.repo.worktree_config
        if spec is None or not self.seed_local_config:
            return
        source = Path(spec.source_dir).expanduser().resolve()
        pending = []
        for name in spec.files:
            try:
                target = self._local_config_path(self.path.resolve(), name)
                tracked = git(self.path, "ls-files", "--", name)
                ignored = git(self.path, "check-ignore", "--", name)
                if not tracked.ok or tracked.stdout or not ignored.ok:
                    raise ExecutionError(f"worktree 配置必须未被跟踪且被 Git 忽略：{name}")
                if target.is_file():
                    continue
                original = self._local_config_path(source, name)
                if target.exists() or not original.is_file():
                    raise ExecutionError(f"worktree 配置缺少源文件或目标不是普通文件：{name}")
                pending.append((name, original, target))
            except OSError:
                raise ExecutionError(f"无法检查 worktree 配置：{name}") from None
        for name, original, target in pending:
            created = False
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                with original.open("rb") as src:
                    with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as dst:
                        created = True
                        shutil.copyfileobj(src, dst)
            except OSError:
                if created:
                    target.unlink(missing_ok=True)
                raise ExecutionError(f"无法初始化 worktree 配置：{name}") from None

    def _check_local_config_delivery(self) -> None:
        spec = self.repo.worktree_config
        if self.direct is not None or spec is None:
            return
        for name in spec.files:
            tracked = git(self.path, "ls-files", "--", name)
            history = git(self.path, "log", "-1", "--format=%H", f"{self._base_sha}..HEAD", "--", name)
            ignored = git(self.path, "check-ignore", "--", name)
            if not tracked.ok or not history.ok or tracked.stdout or history.stdout or not ignored.ok:
                raise ExecutionError(f"禁止交付本地 worktree 配置（必须未被跟踪且被 Git 忽略）：{name}")

    def prepare(self, base_sha: str) -> Path:
        self._base_sha = base_sha
        if self.direct is not None:
            return self._prepare_direct()
        if self.reuse is not None:
            path = self._prepare_reuse()
            self._seed_local_config()
            return path
        self._ensure_cache()
        self._ensure_commit(base_sha)
        # `worktree add` 会写 cache 的 `worktrees/` 与 refs；并发执行时同一 cache
        # 上会同时有多个 attempt 在建自己的 worktree，必须串起来做，否则会撞
        # `cannot lock ref` 或写坏 worktrees 元数据。校验分支是否存在也在同一把
        # 锁里：先查后建之间不能被别的 attempt 插进来。
        with _cache_lock(self.cache):
            if git(self.cache, "rev-parse", "--verify", f"refs/heads/{self.branch}").ok:
                raise ExecutionError(f"分支已存在，拒绝覆盖: {self.branch}")
            remote_branch = git(self.cache, "rev-parse", "--verify", f"refs/remotes/origin/{self.branch}")
            if remote_branch.ok:
                raise ExecutionError(f"远端分支已存在，拒绝覆盖: {self.branch}")
            if self.path.exists():
                # 上一轮残留，先尝试正常移除
                self.remove(force=True)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            add = self._git_cached(
                self.cache,
                "worktree",
                "add",
                "--no-track",
                "-b",
                self.branch,
                str(self.path),
                base_sha,
                timeout=600,
            )
            if not add.ok:
                raise GitError("创建 worktree 失败", stderr=clean(add.stderr), returncode=add.returncode)
        self._seed_local_config()
        return self.path

    def _prepare_direct(self) -> Path:
        """直接使用面板指定的项目目录：不克隆、不建分支、不建 worktree。"""
        path = self.direct
        if path is None:
            raise ExecutionError("未指定项目目录")
        if not path.exists():
            raise ExecutionError(f"项目目录不存在: {path}")
        if not path.is_dir():
            raise ExecutionError(f"项目目录不是文件夹: {path}")
        if not git(path, "rev-parse", "--git-dir").ok:
            raise ExecutionError(f"项目目录不是 git 仓库: {path}")
        self.path = path
        return path

    def _prepare_reuse(self) -> Path:
        """接着用上一轮的 worktree：保留未提交改动，只把分支名改成当前 attempt。"""
        path = self.reuse
        if path is None or not path.is_dir():
            raise ExecutionError(f"要复用的 worktree 不存在: {path}")
        if not git(path, "rev-parse", "--git-dir").ok:
            raise ExecutionError(f"要复用的目录不是 git worktree: {path}")
        self.path = path
        current = git_out(path, "rev-parse", "--abbrev-ref", "HEAD")
        # 旧实现只认 codex/ 前缀，zcode 等其他执行器的复用分支不会被改名，
        # 推送时 self.branch 是新名字、本地 HEAD 还挂在旧 attempt 分支上，push 必挂
        if current and current != self.branch and current.startswith(f"{self.prefix}/"):
            # branch -m 只改名不切换，工作区里的改动原样保留
            git(path, "branch", "-m", self.branch)
        return path

    def prepare_direct_commit(self) -> None:
        """Never attribute edits already present at dispatch to an automated run."""
        head = git_out(self.path, "rev-parse", "--verify", "HEAD")
        branch = git(self.path, "symbolic-ref", "--short", "HEAD")
        if not branch.ok:
            raise GateError("目录模式自动提交要求检出本地分支（不能是 detached HEAD）")
        status = git(self.path, "status", "--porcelain", "-z", "--untracked-files=all", "--ignore-submodules=none", check=True)
        if status.stdout:
            raise GateError("目录模式自动提交要求干净的工作区和暂存区。请先保存已有改动，或关闭自动提交")
        self.direct_base, self.direct_branch = head, branch.stdout.strip()
        self.assert_direct_base()

    def assert_direct_base(self) -> None:
        if self.direct_base is None:
            return
        head = git_out(self.path, "rev-parse", "--verify", "HEAD")
        branch = git(self.path, "symbolic-ref", "--short", "HEAD")
        if not branch.ok or head != self.direct_base or branch.stdout.strip() != self.direct_branch:
            raise GateError("自动提交前项目分支或 HEAD 已变化；不提交或推送，请人工核对")

    def diff_base(self, base_sha: str) -> str:
        """直接目录模式用任务开始时的 HEAD（不自动提交时取当前 HEAD）。"""
        if self.direct is None:
            return base_sha
        return self.direct_base or git_out(self.path, "rev-parse", "HEAD")

    def remove(self, *, force: bool = False) -> None:
        """删掉本 attempt 的 worktree。并发执行时与别的 attempt 的 add 串行。"""
        if self.direct is not None:
            return  # 用户目录不是本次创建的隔离 worktree。
        with _cache_lock(self.cache):
            if self.path.exists():
                args = ["worktree", "remove"]
                if force:
                    args.append("--force")
                args.append(str(self.path))
                self._git_cached(self.cache, *args, timeout=600)
                if self.path.exists() and force:
                    self._git_cached(self.cache, "worktree", "prune")
            else:
                self._git_cached(self.cache, "worktree", "prune")

    # -- 变更检查 ----------------------------------------------------------
    def collect_changes(self, base_sha: str) -> list[Change]:
        changes: dict[str, Change] = {}

        # codex 明确被禁止提交，但它可能仍然提交了 —— 一并纳入检查
        diff = git(self.path, "diff", "--no-renames", "--name-status", "-z", base_sha, "--", check=True)
        if diff.ok:
            for status, path in _parse_name_status(diff.stdout):
                changes[path] = Change(status, path)

        status_out = git(self.path, "status", "--porcelain", "-z", "-uall", "--no-renames", check=True).stdout
        for entry in status_out.split("\0"):
            if len(entry) < 4:
                continue
            code = entry[:2].strip() or "M"
            path = entry[3:]
            changes.setdefault(path, Change(code, path))
        return sorted(changes.values(), key=lambda c: c.path)

    def inspect(self, changes: list[Change], *, max_file_bytes: int) -> list[str]:
        """确定性检查：路径逃逸、符号链接、超大文件、敏感特征。"""
        problems: list[str] = []
        root = self.path.resolve()
        for change in changes:
            path = change.path
            parts = Path(path).parts
            if path.startswith("/") or ".." in parts:
                problems.append(f"{path}: 非法路径（绝对路径或包含 ..）")
                continue
            target = root / path
            if change.is_delete:
                continue
            if os.path.islink(target):
                try:
                    resolved = target.resolve()
                except OSError:
                    problems.append(f"{path}: 符号链接无法解析")
                    continue
                if not os.path.normcase(str(resolved)).startswith(os.path.normcase(str(root))):
                    problems.append(f"{path}: 符号链接逃逸出工作区（→ {resolved}）")
                continue
            if not target.exists():
                continue
            try:
                raw_size = target.stat().st_size
            except OSError:
                continue
            size = raw_size
            if raw_size > max_file_bytes:
                # 只有磁盘上已超限的文件才多花 git 调用。Windows 上 CRLF 会让
                # 文本文件的 raw 尺寸虚高（事故里 4,212,919 vs 入库 4,107,101），
                # 而提交保存的是 clean 过滤后的 blob，limit 必须按它来量。
                # 测不出来就保持 raw 尺寸：坏掉的 filter 不能把超大文件洗小放行。
                stored = _stored_blob_size(self.path, path)
                if stored is not None:
                    size = stored
            if size > max_file_bytes:
                problems.append(f"{path}: 文件过大（{size} 字节 > {max_file_bytes}）")
                continue
            if _looks_binary(target):
                continue
            try:
                data = target.read_bytes()
            except OSError:
                continue
            for marker in _SECRET_MARKERS:
                if marker.search(data):
                    problems.append(f"{path}: 命中凭据特征 {marker.pattern.decode('utf-8', 'replace')}")
                    break
        return problems

    def submodules(self) -> list[str]:
        out = git(self.path, "ls-files", "-s").stdout
        return [line.split("\t", 1)[1] for line in out.splitlines() if line.startswith("160000")]

    def stage_and_commit(self, message: str) -> str:
        self._check_local_config_delivery()
        add = git(self.path, "add", "-A")
        if not add.ok:
            raise GitError("git add 失败", stderr=clean(add.stderr))
        diff = git(self.path, "diff", "--cached", "--name-only")
        if not diff.stdout.strip():
            # 工作区已干净：执行器自己提交过了。这不是失败——新版 prompt 允许
            # 执行器 commit（提交与推送仍归交付流程，但不再禁止它先提交）。
            # 只要 HEAD 已经越过基线，就把它当成已提交，继续走推送/PR。
            # 真的没有任何改动时（HEAD 等于基线），仍按原样报错。
            head = git_out(self.path, "rev-parse", "HEAD")
            if head and head != self._base_sha:
                return head
            raise ExecutionError("没有可提交的改动")
        commit = git(self.path, "commit", "-m", message)
        if not commit.ok:
            raise GitError("git commit 失败", stderr=clean(commit.stderr))
        return git_out(self.path, "rev-parse", "HEAD")

    def push(self, *, timeout: float = 600) -> None:
        res = git(self.path, "push", "--set-upstream", "origin", self.branch, timeout=timeout)
        if not res.ok:
            # 非快进说明有并发写者；停止并报警，绝不 force push
            raise GitError(
                f"推送分支失败（未使用 --force）: {self.branch}",
                stderr=clean(res.stderr),
                returncode=res.returncode,
            )

    def stage_paths_and_commit(self, paths: list[str], message: str) -> str:
        """Only commit the gate-approved paths, not the rest of the live index."""
        if not paths or self.direct_base is None:
            raise ExecutionError("没有准备好自动提交的基线或文件列表")
        self.assert_direct_base()
        if any("\ufffd" in path for path in paths):
            raise GateError("自动提交遇到无法无损读取的 Git 路径，请人工提交")

        def pathspec(items):
            return b"".join(item.encode("utf-8") + b"\0" for item in items)

        pathspec_args = ("--pathspec-from-file=-", "--pathspec-file-nul")
        # --only ignores unrelated staged files; untracked files need an intent-to-add
        # entry to be selectable. Only prepare entries for the approved literal paths.
        untracked = set(git(self.path, "ls-files", "--others", "--exclude-standard", "-z", check=True).stdout.split("\0"))
        new_paths = untracked.intersection(paths)
        if new_paths:
            git(self.path, "--literal-pathspecs", "add", "--intent-to-add", *pathspec_args,
                input_bytes=pathspec(sorted(new_paths)), check=True)
        try:
            self.assert_direct_base()
            git(self.path, "--literal-pathspecs", "commit", "--only", "-m", message, *pathspec_args,
                input_bytes=pathspec(paths), check=True)
        except HandoffError:
            if new_paths:
                # On failure drop only the intent-to-add entries we had to create.
                # Paths now staged with actual content are left alone.
                staged = git(self.path, "diff", "--cached", "--no-renames", "--name-only", "-z")
                if staged.ok:
                    intent_only = new_paths.difference(staged.stdout.split("\0"))
                    if intent_only:
                        git(self.path, "--literal-pathspecs", "reset", "-q", "HEAD", *pathspec_args,
                            input_bytes=pathspec(sorted(intent_only)))
            raise
        return git_out(self.path, "rev-parse", "HEAD")

    def push_current(self, head_sha: str, *, timeout: float = 600) -> str:
        if self.direct_branch is None or self.direct_base is None:
            raise ExecutionError("没有准备好直接目录的推送基线")
        push_direct_commit(self.path, self.direct_branch, head_sha, self.direct_base, timeout=timeout)
        return self.direct_branch

    def diff_stat(self, base_sha: str) -> str:
        out = git(self.path, "diff", "--stat", f"{base_sha}..HEAD").stdout.strip()
        return clean(out, 4000)


def _parse_name_status(raw: str) -> list[tuple[str, str]]:
    parts = [p for p in raw.split("\0")]
    out: list[tuple[str, str]] = []
    i = 0
    while i < len(parts):
        status = parts[i].strip()
        if not status:
            i += 1
            continue
        if status.startswith("R") or status.startswith("C"):
            if i + 2 >= len(parts):
                break
            out.append((status[0], parts[i + 2]))
            i += 3
        else:
            if i + 1 >= len(parts):
                break
            out.append((status[0], parts[i + 1]))
            i += 2
    return out


def _looks_binary(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            chunk = fh.read(8000)
    except OSError:
        return True
    if b"\0" in chunk:
        return True
    try:
        # 只探测开头 8000 字节，绝不把整份大文件解码成文本。final=False 允许读取
        # 边界正好切在一个多字节 UTF-8 字符中间（通用 UTF-8 长文本很常见），
        # 那不算二进制；真正的非法字节序列仍会被判为二进制。
        codecs.getincrementaldecoder("utf-8")().decode(chunk, final=False)
    except UnicodeDecodeError:
        return True
    return False
