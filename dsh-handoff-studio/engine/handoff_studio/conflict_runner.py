"""Tool-free conflict resolution adapter for the handoff worker.

The bridge contract is POST /conflict/resolve with prompt, files, provider,
model, effort, taskId and attempt; a successful response is {"files": {path: text}}.
Only the bridge may call the model, and it must enforce that no tools are exposed.
"""
from __future__ import annotations

import ipaddress
import json
import os
import stat
import subprocess
import time
import uuid
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit, urlunsplit
from urllib.request import ProxyHandler, build_opener

from handoff.codex_runner import CodexOutcome, sanitized_env
from handoff.http_client import HttpClient, _NoRedirect
from handoff.gitcmd import git_binary

_MAX_FILE = 1024 * 1024
_MAX_TOTAL = 4 * 1024 * 1024
_MAX_FILES = 100
_MAX_RESPONSE = 24 * 1024 * 1024
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _cancelled(event):
    return event is not None and event.is_set()


def _local_url(value):
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        raise ValueError("invalid bridge URL")
    host = parts.hostname
    if host.lower() == "localhost":
        # Do not trust DNS or the hosts file for bearer-token destinations.
        host = "127.0.0.1"
    else:
        ip = ipaddress.ip_address(host)
        if not ip.is_loopback:
            raise ValueError("bridge must be loopback")
        host = f"[{host}]" if ip.version == 6 else host
    port = parts.port
    netloc = host + (f":{port}" if port else "")
    return urlunsplit((parts.scheme, netloc, parts.path.rstrip("/") + "/conflict/resolve", "", ""))


def _paths(root):
    proc = subprocess.run(
        [git_binary(), "diff", "--name-only", "--diff-filter=U", "-z"], cwd=root,
        env=sanitized_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=30, check=True,
    )
    raw = proc.stdout
    if not raw or not raw.endswith(b"\0") or len(raw) > _MAX_TOTAL:
        raise ValueError("no conflicts or invalid git output")
    paths = [part.decode("utf-8", "strict") for part in raw[:-1].split(b"\0")]
    if len(paths) > _MAX_FILES or len(set(paths)) != len(paths):
        raise ValueError("invalid conflict path set")
    folded = set()
    for path in paths:
        p = PurePosixPath(path)
        parts = path.split("/")
        if (not path or p.is_absolute() or "\\" in path or ":" in path
                or any(x in ("", ".", "..") or x.casefold() == ".git" for x in parts)
                or any(x.endswith((" ", ".")) for x in parts)):
            raise ValueError("unsafe conflict path")
        key = path.casefold() if os.name == "nt" else path
        if key in folded:
            raise ValueError("aliased conflict paths")
        folded.add(key)
    return paths


def _check_path(root, rel):
    current = root
    for component in rel.split("/"):
        current = current / component
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE:
            raise ValueError("links are not allowed")
        if current != root / Path(rel) and not stat.S_ISDIR(info.st_mode):
            raise ValueError("invalid parent directory")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_FILE:
        raise ValueError("conflict file is not a safe regular file")
    return info


def _snapshot(root, rel):
    before = _check_path(root, rel)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(root / Path(rel), flags)
    try:
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not os.path.samestat(before, opened) or not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
                raise ValueError("file changed while opening")
            data = stream.read(_MAX_FILE + 1)
            after = os.fstat(stream.fileno())
            if len(data) > _MAX_FILE or b"\0" in data or opened.st_size != len(data) or opened.st_mtime_ns != after.st_mtime_ns or opened.st_size != after.st_size:
                raise ValueError("invalid or changing file")
            text = data.decode("utf-8", "strict")
            if not os.path.samestat(after, _check_path(root, rel)):
                raise ValueError("file changed while reading")
            return text, data, after
    except BaseException:
        raise


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def conflict_sandbox_runner(runner, wt, prompt, task_id, attempt, cancel_event):
    """Resolve only existing unmerged regular files; return a CodexOutcome."""
    started = time.monotonic()
    run_id = uuid.uuid4().hex

    def outcome(status, message, result=None):
        return CodexOutcome(status=status, result=result, message=message, run_id=run_id,
                            duration_seconds=time.monotonic() - started)

    handles = []
    try:
        if _cancelled(cancel_event):
            raise ValueError("cancelled")
        if not isinstance(prompt, str) or not isinstance(runner.provider, str) or not runner.provider.strip() or not isinstance(runner.model, str) or not runner.model.strip() or not isinstance(runner.token, str) or not runner.token:
            raise ValueError("missing prompt, provider, model or bridge token")
        url = _local_url(runner.bridge_url)
        root = Path(wt).absolute()
        root_info = root.lstat()
        if not stat.S_ISDIR(root_info.st_mode) or stat.S_ISLNK(root_info.st_mode) or getattr(root_info, "st_file_attributes", 0) & _REPARSE:
            raise ValueError("unsafe worktree")
        paths = _paths(root)
        snapshots = {path: _snapshot(root, path) for path in paths}
        if sum(len(item[1]) for item in snapshots.values()) > _MAX_TOTAL:
            raise ValueError("conflict files too large")
        if _cancelled(cancel_event):
            raise ValueError("cancelled")
        timeout = float(runner.timeout_seconds)
        # 上限跟随 runner 自己的预算（DSH 单轮 12 小时，见
        # runner.DEFAULT_RUN_TIMEOUT_SECONDS）。这里原先写死 3600，等于把
        # 「整轮 12 小时」的配置在冲突解决这条路上重新掐回 1 小时：一单跑到
        # 冲突时既不能用满预算，还会在超出时直接抛 invalid timeout。
        # 仍然拒绝非正数/非有限值：那才是真正的配置错误。
        if not (0 < timeout < float("inf")):
            raise ValueError("invalid timeout")
        body = {"prompt": prompt, "files": {p: snapshots[p][0] for p in paths},
                "provider": runner.provider, "model": runner.model, "effort": runner.effort,
                "taskId": task_id, "attempt": attempt}
        client = HttpClient(timeout=timeout, allow_private=True, retries=0)
        # Environment proxy settings must never forward the bearer token off-host.
        client._opener = build_opener(ProxyHandler({}), _NoRedirect)
        response = client.request(
            "POST", url, headers={"Authorization": f"Bearer {runner.token}",
                                  "Content-Type": "application/json", "Accept": "application/json"},
            body=json.dumps(body, ensure_ascii=True), max_redirects=0)
        if _cancelled(cancel_event):
            raise ValueError("cancelled")
        if response.status != 200 or len(response.body) > _MAX_RESPONSE:
            raise ValueError("bridge request failed or response too large")
        payload = json.loads(response.body, object_pairs_hook=_unique_object)
        if not isinstance(payload, dict) or set(payload) != {"files"} or not isinstance(payload["files"], dict) or set(payload["files"]) != set(paths):
            raise ValueError("response does not match conflict paths")
        replacements = {}
        for path, text in payload["files"].items():
            if not isinstance(text, str) or "\0" in text:
                raise ValueError("invalid replacement")
            data = text.encode("utf-8", "strict")
            if len(data) > _MAX_FILE:
                raise ValueError("replacement too large")
            replacements[path] = data
        if sum(map(len, replacements.values())) > _MAX_TOTAL:
            raise ValueError("replacements too large")
        if _paths(root) != paths or _cancelled(cancel_event):
            raise ValueError("conflicts changed or cancelled")
        # Hold handles to the verified inodes. Check every file before writing any.
        for path in paths:
            info = _check_path(root, path)
            flags = os.O_RDWR | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(root / Path(path), flags)
            stream = os.fdopen(fd, "r+b")
            handles.append((path, stream))
            opened = os.fstat(stream.fileno())
            original = snapshots[path]
            if (not os.path.samestat(info, opened) or not os.path.samestat(original[2], opened)
                    or opened.st_nlink != 1 or stream.read(_MAX_FILE + 1) != original[1]
                    or not os.path.samestat(opened, _check_path(root, path))):
                raise ValueError("conflict file changed")
        if _cancelled(cancel_event):
            raise ValueError("cancelled")
        # No cancellation checks inside this short commit phase: partial cancellation
        # must not leave a deliberately half-applied set. Roll back on write error.
        written = []
        try:
            for path, stream in handles:
                if not os.path.samestat(os.fstat(stream.fileno()), _check_path(root, path)):
                    raise ValueError("conflict file replaced")
                written.append((path, stream))
                stream.seek(0)
                stream.write(replacements[path])
                stream.truncate()
                stream.flush()
        except Exception:
            for path, stream in reversed(written):
                try:
                    stream.seek(0)
                    stream.write(snapshots[path][1])
                    stream.truncate()
                    stream.flush()
                except Exception:
                    pass
            raise
        return outcome("completed", "Conflicts resolved", {"status": "completed", "summary": "Conflicts resolved", "changed_paths": paths})
    except Exception as exc:
        # Do not leak source content, bearer tokens or model output in logs.
        return outcome("failed", f"Conflict resolution failed ({type(exc).__name__})")
    finally:
        for _, stream in handles:
            stream.close()
