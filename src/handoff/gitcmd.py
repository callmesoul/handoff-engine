"""subprocess 封装。不经过 shell，不拼接字符串，不做 eval。

git 的绝对路径显式解析，不依赖调用方 PATH（见 executil）。
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import executil
from .errors import GitError, SchemaError
from .sanitize import clean


def git_env(force_windows: bool | None = None) -> dict[str, str]:
    """git 子进程的固定环境。Windows 上没有叫 true 的程序，不设 GIT_ASKPASS。"""
    windows = (os.name == "nt") if force_windows is None else force_windows
    env = {
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
        "LC_ALL": "C.UTF-8",
    }
    # ssh 层的兜底超时：远端 sshd 半死（连接建立但不响应）时，git fetch 会把
    # 调用线程挂到天荒地老——subprocess 的 timeout 在 Windows 上可能永远等
    # 不到（孙进程握着管道时 join 无界）。BatchMode 禁一切交互提示，
    # ConnectTimeout/ServerAlive 让死连接十秒内自己断掉。环境里已有
    # GIT_SSH_COMMAND 时不覆盖，尊重调用方的自定义。
    env["GIT_SSH_COMMAND"] = os.environ.get(
        "GIT_SSH_COMMAND",
        "ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=5 -o ServerAliveCountMax=2",
    )
    if not windows:
        env["GIT_ASKPASS"] = "true"
    return env

_git_bin: str | None = None


def git_binary() -> str:
    global _git_bin
    if _git_bin is None:
        _git_bin = executil.require(
            "git",
            env_var="HANDOFF_GIT",
            hint="安装 git，或把 git 目录加入 PATH",
        )
    return _git_bin


def reset_binary_cache() -> None:
    global _git_bin
    _git_bin = None


@dataclass
class Result:
    argv: list[str]
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def run(
    argv: list[str],
    cwd: str | Path | None = None,
    timeout: float = 120,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    input_bytes: bytes | None = None,
    check_env: bool = True,
    inherit_env: bool = True,
) -> Result:
    if input_text is not None and input_bytes is not None:
        raise ValueError("input_text and input_bytes are mutually exclusive")
    if inherit_env:
        full_env = dict(os.environ)
    else:
        # verifier 脚本只拿到进程启动所需的非敏感基础环境，以及调用方显式注入项。
        safe_names = (
            "PATH", "SystemRoot", "WINDIR", "COMSPEC", "PATHEXT",
            "HOME", "USERPROFILE", "TMP", "TEMP", "TMPDIR",
            "LANG", "LC_ALL", "TERM",
        )
        full_env = {name: os.environ[name] for name in safe_names if name in os.environ}
    if check_env:
        full_env.update(git_env())
    if env:
        full_env.update(env)
    if os.path.isabs(argv[0]):
        executil.with_binary_dir(full_env, argv[0])
    # Bytes go straight to the child, bypassing Windows text-mode stdin's LF→CRLF
    # translation. Git plumbing indexes stdin verbatim, including with
    # hash-object --stdin, so translating here corrupts blob bytes and digests.
    binary_input = input_bytes is not None
    try:
        # 必须用 Popen 而非 subprocess.run：Windows 上 run() 超时后会在自己内部
        # 做一次无超时的 communicate（孙进程握着 stdout/stderr 管道时永久挂死），
        # 下面的 TimeoutExpired 分支根本没机会执行（线上已实际挂死过面板同步线程）。
        # Popen 把进程句柄留给本函数，超时击杀整棵进程树后用有界 drain 收尸。
        process = subprocess.Popen(
            argv,
            cwd=str(cwd) if cwd else None,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **(
                {"text": False}
                if binary_input
                else {"text": True, "encoding": "utf-8", "errors": "replace"}
            ),
            env=full_env,
            shell=False,
        )
    except FileNotFoundError as exc:
        raise GitError(
            f"命令不存在: {argv[0]}（cwd={cwd}，PATH={full_env.get('PATH', '<empty>')}）",
            args=argv,
        ) from exc
    except NotADirectoryError as exc:
        raise GitError(f"工作目录不存在或不是目录: {cwd}", args=argv) from exc
    except PermissionError as exc:
        raise GitError(f"无法执行 {argv[0]}（权限不足）", args=argv) from exc
    try:
        stdout, stderr = process.communicate(
            input_bytes or b"" if binary_input else input_text, timeout=timeout
        )
    except subprocess.TimeoutExpired as exc:
        # Windows 上 git 会再拉起 ssh 等孙进程：只 kill git 本体时，孙进程可能
        # 还握着 stdout/stderr 管道，下面紧接着的无超时 communicate 会永久
        # 挂住调用线程——store 的事务锁也随之被拿死，整个面板停摆（2026-12-18
        # box-server-local sshd 半死不拉活时，studio 的执行线程就这样卡了
        # 十几分钟）。先杀整棵进程树；收尸的 communicate 也限定短超时，
        # 拿不回输出就放弃，绝不无限等。
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                    capture_output=True,
                    timeout=10,
                )
            except (OSError, subprocess.TimeoutExpired):
                process.kill()
        else:
            process.kill()
        raise GitError(
            f"命令超时（{timeout}s）: {' '.join(argv[:3])}",
            args=argv,
            stderr=clean(_drain_after_kill(process, exc)),
        ) from exc
    if binary_input:
        stdout = (stdout or b"").decode("utf-8", "replace")
        stderr = (stderr or b"").decode("utf-8", "replace")
    return Result(argv=argv, returncode=process.returncode, stdout=stdout, stderr=stderr)


def _drain_after_kill(process: subprocess.Popen, exc: subprocess.TimeoutExpired) -> str:
    """超时击杀后尽量收回已产出的 stderr；管道被孤儿孙进程占住就短超时放弃。"""
    try:
        _stdout, stderr = process.communicate(timeout=10)
        return stderr if stderr else clean(exc.stderr)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return clean(exc.stderr)


def git(
    cwd: str | Path, *args: str, timeout: float = 120,
    input_text: str | None = None, input_bytes: bytes | None = None, check: bool = False,
) -> Result:
    argv = [git_binary(), *args]
    result = run(argv, cwd=cwd, timeout=timeout, input_text=input_text, input_bytes=input_bytes)
    if check and not result.ok:
        raise GitError(
            f"git {' '.join(args[:3])} 失败（exit {result.returncode}）",
            args=argv,
            stderr=clean(result.stderr),
            returncode=result.returncode,
        )
    return result


def git_out(cwd: str | Path, *args: str, timeout: float = 120) -> str:
    return git(cwd, *args, timeout=timeout, check=True).stdout.strip()


def resolve_remote_ref(repo, ref: str) -> str:
    """在有后端凭据的机器上把分支固定为完整提交 SHA。"""
    remote = repo.remote_url
    result = git(".", "ls-remote", remote, f"refs/heads/{ref}", timeout=120)
    if not result.ok or not result.stdout.strip():
        raise SchemaError(
            f"无法在后端远端仓库 {repo.id}（{remote}）上找到分支 {ref}: "
            f"{clean(result.stderr, 500)}\n"
            "提示：worker 必须能只读后端仓库，且 config/repositories.yaml 的 remote/分支必须正确。"
        )
    sha = result.stdout.split()[0].strip()
    if len(sha) not in (40, 64):
        raise SchemaError(f"{repo.id}:{ref} 返回的 SHA 不完整: {sha}")
    return sha


def push_rejected(result: Result) -> bool:
    text = (result.stderr + result.stdout).lower()
    markers = (
        "non-fast-forward",
        "fetch first",
        "rejected",
        "failed to push some refs",
        "updates were rejected",
        "stale info",
    )
    return any(m in text for m in markers)
