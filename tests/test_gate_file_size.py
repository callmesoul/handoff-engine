"""Gate 超大文件检查按 Git 实际入库的字节数判断。

事故：Windows 隔离 worktree 里生成的 docs/openapi.json 在磁盘上是 CRLF，
raw 4,212,919 字节超过 4 MiB 上限被拒；但仓库声明了 text eol=lf 且
core.autocrlf=true，Git 实际入库的 LF blob 只有 4,107,101 字节，本应通过。

这里钉住：
- 只有 raw 已超限的文件才去问 Git，按入库 blob 尺寸判定；
- 真正超限（含规范化后仍超限）照旧拒绝，报的是入库尺寸；
- 规范化后放行的文件仍走二进制探测与凭据扫描（含跨 8000 字节探测边界的 UTF-8 大文本）；
- clean filter 失败 / Git 不可用时退回 raw 尺寸（fail closed）；
- 端到端 worker 通过 FakeCodex 写出 CRLF 文件后可正常提交并推送 LF blob。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from handoff import ids, workspace as workspace_module
from handoff.config import Config, RepoConfig
from handoff.errors import GitError
from handoff.store import Actor, TaskStore
from handoff.worker import Worker, WorkerOptions
from handoff.workspace import Change, Workspace
from helpers import (
    FakeCodex,
    FakeHost,
    git,
    make_bare_remote,
    make_store_repo,
    make_task,
    repo_entry,
    write_config,
)

OPENAPI_PATH = "docs/openapi.json"
OPENAPI_ATTR = f"{OPENAPI_PATH} text eol=lf\n"


# -- 构造数据 ---------------------------------------------------------------


def _openapi_document(lines: int = 400, *, suffix: bytes = b"") -> bytes:
    """一份 LF 结尾的 JSON-ish UTF-8 文档（每行一个 operation）。"""
    line = b'{"path":"/api/v1/orders","method":"GET","summary":"list orders"}\n'
    return line * lines + suffix


def _crlf(content: bytes) -> bytes:
    assert b"\r" not in content
    return content.replace(b"\n", b"\r\n")


def _limit_between(lf_content: bytes, raw_content: bytes) -> int:
    """取一个落在「入库尺寸 <= 上限 < 磁盘尺寸」之间的上限。"""
    limit = (len(lf_content) + len(raw_content)) // 2
    assert len(lf_content) <= limit < len(raw_content)
    return limit


def _init_repo(
    path: Path,
    *,
    attributes: str | None = None,
    autocrlf: bool = False,
    commit: dict[str, bytes] | None = None,
) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "test")
    if autocrlf:
        git(path, "config", "core.autocrlf", "true")
    if attributes is not None:
        (path / ".gitattributes").write_bytes(attributes.encode("utf-8"))
    for rel, data in (commit or {}).items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    if attributes is not None or commit:
        git(path, "add", "-A")
        git(path, "commit", "-q", "-m", "seed")
    return path


def _write_raw(repo: Path, rel: str, data: bytes) -> Path:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def _workspace(repo: Path, tmp_path: Path) -> Workspace:
    ws = Workspace(RepoConfig(id="org/api", role="backend"), tmp_path, "gate-task", 1)
    ws.path = repo
    return ws


# -- Workspace.inspect 单元回归 -------------------------------------------------


def test_crlf_inflated_file_within_committed_limit_is_accepted(tmp_path):
    """(a) 磁盘上因 CRLF 超限、Git 规范化后不超限的 UTF-8 文档必须放行。"""
    lf = _openapi_document(400)
    raw = _crlf(lf)
    limit = _limit_between(lf, raw)
    repo = _init_repo(
        tmp_path / "repo",
        attributes=OPENAPI_ATTR,
        autocrlf=True,
        commit={OPENAPI_PATH: b'{"openapi":"3.1.0"}\n'},
    )
    target = _write_raw(repo, OPENAPI_PATH, raw)
    assert target.stat().st_size == len(raw) > limit

    ws = _workspace(repo, tmp_path)
    changes = ws.collect_changes("HEAD")
    assert [c.path for c in changes] == [OPENAPI_PATH]

    assert ws.inspect(changes, max_file_bytes=limit) == []

    # 前提核对：Git 真正入库的是 LF blob，尺寸 <= 上限。
    blob = git(repo, "hash-object", f"--path={OPENAPI_PATH}", "--", OPENAPI_PATH)
    stored = int(git(repo, "cat-file", "-s", blob))
    assert stored == len(lf) <= limit


def test_crlf_oversized_untracked_file_with_windows_style_path_is_accepted(tmp_path):
    """未跟踪文件同样按入库尺寸判定；路径含空格、中文与正斜杠目录。"""
    rel = "docs/接口 说明.txt"
    lf = ("订单接口说明：返回状态字段。\n" * 600).encode("utf-8")
    raw = _crlf(lf)
    limit = _limit_between(lf, raw)
    repo = _init_repo(tmp_path / "repo", attributes="*.txt text eol=lf\n", autocrlf=True)
    _write_raw(repo, rel, raw)

    ws = _workspace(repo, tmp_path)
    changes = ws.collect_changes("HEAD")
    assert [(c.status, c.path) for c in changes] == [("??", rel)]

    assert ws.inspect(changes, max_file_bytes=limit) == []

    blob = git(repo, "hash-object", f"--path={rel}", "--", rel)
    assert int(git(repo, "cat-file", "-s", blob)) == len(lf) <= limit


def test_genuinely_oversized_file_remains_rejected(tmp_path):
    """(b) 真正超限（这里没 CRLF 可膨胀）的文件照旧被拒。"""
    lf = _openapi_document(400)
    limit = len(lf) - 100
    repo = _init_repo(
        tmp_path / "repo",
        attributes=OPENAPI_ATTR,
        autocrlf=True,
        commit={OPENAPI_PATH: b"{}\n"},
    )
    _write_raw(repo, OPENAPI_PATH, lf)

    ws = _workspace(repo, tmp_path)
    problems = ws.inspect([Change("M", OPENAPI_PATH)], max_file_bytes=limit)

    assert problems == [f"{OPENAPI_PATH}: 文件过大（{len(lf)} 字节 > {limit}）"]


def test_crlf_file_still_over_limit_is_rejected_with_committed_size(tmp_path):
    """规范化后仍超限：拒绝，且报错里的尺寸是入库尺寸而不是 CRLF 膨胀值。"""
    lf = _openapi_document(400)
    raw = _crlf(lf)
    limit = len(lf) - 100
    assert len(raw) > len(lf) > limit
    repo = _init_repo(
        tmp_path / "repo",
        attributes=OPENAPI_ATTR,
        autocrlf=True,
        commit={OPENAPI_PATH: b"{}\n"},
    )
    _write_raw(repo, OPENAPI_PATH, raw)

    ws = _workspace(repo, tmp_path)
    changes = ws.collect_changes("HEAD")
    assert [c.path for c in changes] == [OPENAPI_PATH]

    assert ws.inspect(changes, max_file_bytes=limit) == [
        f"{OPENAPI_PATH}: 文件过大（{len(lf)} 字节 > {limit}）"
    ]


def test_crlf_file_passing_normalization_is_still_secret_scanned(tmp_path):
    """规范化后尺寸达标，只是不再触发大小门；凭据扫描照常执行（标记在 8000 字节之后）。"""
    secret = b"ghp_" + b"A1" * 12
    lf = _openapi_document(400, suffix=b'{"example":"' + secret + b'"}\n')
    raw = _crlf(lf)
    limit = _limit_between(lf, raw)
    repo = _init_repo(
        tmp_path / "repo",
        attributes=OPENAPI_ATTR,
        autocrlf=True,
        commit={OPENAPI_PATH: b"{}\n"},
    )
    _write_raw(repo, OPENAPI_PATH, raw)

    ws = _workspace(repo, tmp_path)
    problems = ws.inspect([Change("M", OPENAPI_PATH)], max_file_bytes=limit)

    assert len(problems) == 1
    assert "命中凭据特征" in problems[0]
    assert "文件过大" not in problems[0]


def test_large_utf8_text_straddling_probe_boundary_is_still_secret_scanned(tmp_path):
    """通用 UTF-8 大文本：8000 字节探测边界切在多字节字符中间不算二进制。"""
    secret = b"ghp_" + b"B2" * 12
    prefix = b'{"summary":"'
    padding = b"a" * (7999 - len(prefix))
    first_line = prefix + padding + "汉".encode("utf-8") + b'"}\r\n'
    # 前提：前 8000 字节确实停在一个 3 字节汉字的第一个字节上，整段不是合法 UTF-8。
    assert first_line[:8000].endswith("汉".encode("utf-8")[:1])
    with pytest.raises(UnicodeDecodeError):
        first_line[:8000].decode("utf-8")

    body = b'{"path":"/api/v1/orders","summary":"\xe6\xb1\x89\xe5\xad\x97"}\r\n' * 300
    raw = first_line + body + b'{"token":"' + secret + b'"}\r\n'
    assert raw[:8000] == first_line[:8000]
    lf = raw.replace(b"\r\n", b"\n")
    limit = _limit_between(lf, raw)

    repo = _init_repo(tmp_path / "repo", attributes=OPENAPI_ATTR, autocrlf=True)
    _write_raw(repo, OPENAPI_PATH, raw)

    ws = _workspace(repo, tmp_path)
    problems = ws.inspect([Change("??", OPENAPI_PATH)], max_file_bytes=limit)

    assert len(problems) == 1
    assert "命中凭据特征" in problems[0]
    assert "文件过大" not in problems[0]


@pytest.mark.parametrize("clean_command", ["exit 1", "handoff-no-such-clean-filter-cmd"])
def test_failing_clean_filter_falls_back_to_raw_size(tmp_path, clean_command):
    """clean filter 失败时 git hash-object 仍退出 0 并给出回退内容；必须按 raw 拒绝。"""
    lf = _openapi_document(400)
    raw = _crlf(lf)
    limit = _limit_between(lf, raw)  # 若误信回退后的 LF 尺寸，这个文件会被放行
    repo = _init_repo(
        tmp_path / "repo",
        attributes=f"{OPENAPI_PATH} text eol=lf filter=gatebroken\n",
        autocrlf=True,
    )
    git(repo, "config", "filter.gatebroken.clean", clean_command)
    _write_raw(repo, OPENAPI_PATH, raw)

    ws = _workspace(repo, tmp_path)
    problems = ws.inspect([Change("??", OPENAPI_PATH)], max_file_bytes=limit)

    assert problems == [f"{OPENAPI_PATH}: 文件过大（{len(raw)} 字节 > {limit}）"]


def test_size_probe_falls_back_to_raw_size_outside_git_repository(tmp_path):
    """不是 git 仓库时算不出入库尺寸：退回 raw 尺寸拒绝，不能当作 0 放行。"""
    lf = _openapi_document(400)
    raw = _crlf(lf)
    limit = _limit_between(lf, raw)
    plain = tmp_path / "not-a-repo"
    _write_raw(plain, OPENAPI_PATH, raw)

    ws = _workspace(plain, tmp_path)
    problems = ws.inspect([Change("M", OPENAPI_PATH)], max_file_bytes=limit)

    assert problems == [f"{OPENAPI_PATH}: 文件过大（{len(raw)} 字节 > {limit}）"]


def test_size_probe_git_error_falls_back_to_raw_size(tmp_path, monkeypatch):
    """git 调用抛错（超时/找不到可执行文件）同样 fail closed 到 raw 尺寸。"""
    lf = _openapi_document(400)
    raw = _crlf(lf)
    limit = _limit_between(lf, raw)
    repo = _init_repo(tmp_path / "repo", attributes=OPENAPI_ATTR, autocrlf=True)
    _write_raw(repo, OPENAPI_PATH, raw)
    ws = _workspace(repo, tmp_path)

    def unavailable(*_args, **_kwargs):
        raise GitError("git 不可用")

    monkeypatch.setattr(workspace_module, "git", unavailable)

    problems = ws.inspect([Change("??", OPENAPI_PATH)], max_file_bytes=limit)

    assert problems == [f"{OPENAPI_PATH}: 文件过大（{len(raw)} 字节 > {limit}）"]


# -- 端到端 worker（FakeCodex）-----------------------------------------------------


def _gate_checks(limit: int) -> dict:
    return {
        "test_suites": {},
        "repo_scripts": {},
        "gate": {
            "required_checks": [],
            "high_risk_paths": [".github/**", "infra/prod/**", "**/migrations/**"],
            "deny_auto_merge_if_migration_required": True,
            "max_changed_files": 50,
            "max_file_bytes": limit,
        },
        "verifier": {"output_limit_chars": 2000, "max_parallel": 1},
    }


def _build_worker_repo(tmp_path: Path, *, limit: int):
    work, _bare_handoff = make_store_repo(tmp_path)
    backend = make_bare_remote(
        tmp_path,
        "api",
        {
            ".gitattributes": OPENAPI_ATTR,
            "src/orders/Order.java": "class Order {}\n",
        },
        branch="dev",
    )
    entry = repo_entry("org/api", "backend", backend)
    entry["scope"]["profiles"]["application"]["allowed_paths"] = ["docs/**", "src/**", "tests/**"]
    write_config(
        work,
        repos=[entry, repo_entry("org/web", "frontend", backend)],
        checks=_gate_checks(limit),
    )
    config = Config.load(work)
    base_sha = git(backend, "rev-parse", "dev")
    store = TaskStore(work, config, actor=Actor("worker", "w1"))
    task = make_task(
        ids.task_id(),
        base_sha=base_sha,
        allowed_paths=["docs/**", "src/**", "tests/**"],
    )
    store.create(task)
    return work, config, backend, store, task


def _make_worker(work, config, store, backend, codex):
    options = WorkerOptions(
        worker_id="w1",
        lease_seconds=900,
        auto_merge=False,
        heartbeat_interval_seconds=9999,
        poll_interval_seconds=0,
        merge_timeout_seconds=1800,
    )
    return Worker(
        work,
        config,
        options,
        store=store,
        codex=codex,
        host=FakeHost(remotes={"org/api": backend}),
        logger=lambda _msg: None,
    )


class _CrlfCodex(FakeCodex):
    """按字节精确写出 CRLF 的 docs/openapi.json（FakeCodex 的 write_text 会做换行翻译）。"""

    def __init__(self, raw: bytes):
        super().__init__({OPENAPI_PATH: "placeholder\n"}, message="生成 OpenAPI 文档")
        self.raw = raw

    def run(self, worktree, prompt, *, task_id, attempt, cancel_event=None):
        outcome = super().run(worktree, prompt, task_id=task_id, attempt=attempt, cancel_event=cancel_event)
        # 复现事故环境：仓库开启 core.autocrlf=true，生成器在 Windows 写出的却是 CRLF。
        git(Path(worktree), "config", "core.autocrlf", "true")
        target = Path(worktree) / OPENAPI_PATH
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.raw)
        return outcome


def test_worker_delivers_crlf_inflated_docs_within_committed_limit(tmp_path):
    """端到端：事故形态的 CRLF 文档不再被 gate 误杀，提交里存的是 LF blob。"""
    lf = _openapi_document(400)
    raw = _crlf(lf)
    limit = _limit_between(lf, raw)
    work, config, backend, store, task = _build_worker_repo(tmp_path, limit=limit)
    codex = _CrlfCodex(raw)
    worker = _make_worker(work, config, store, backend, codex)

    processed = worker.run_once()

    assert processed == task["id"]
    assert codex.calls, "FakeCodex 应当被执行"
    current = store.get(task["id"])
    assert current["status"] == "awaiting_merge", current.get("failure")
    assert current["result"]["changed_paths"] == [OPENAPI_PATH]
    branch = current["result"]["branch"]
    stored = int(git(backend, "cat-file", "-s", f"{branch}:{OPENAPI_PATH}"))
    assert stored == len(lf) <= limit


def test_worker_still_rejects_crlf_docs_over_limit_after_normalization(tmp_path):
    """端到端：规范化后仍超限的 CRLF 文档继续被 gate 拒绝，报入库尺寸，不推分支。"""
    lf = _openapi_document(400)
    raw = _crlf(lf)
    limit = len(lf) - 100
    assert len(raw) > len(lf) > limit
    work, config, backend, store, task = _build_worker_repo(tmp_path, limit=limit)
    codex = _CrlfCodex(raw)
    worker = _make_worker(work, config, store, backend, codex)

    worker.run_once()

    current = store.get(task["id"])
    assert current["status"] == "failed"
    assert current["failure"]["stage"] == "gate"
    assert f"{OPENAPI_PATH}: 文件过大（{len(lf)} 字节 > {limit}）" in current["failure"]["message"]
    remote_branches = git(backend, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    assert not any("attempt-1" in branch for branch in remote_branches.splitlines())
