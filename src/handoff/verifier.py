"""结构化验收。

任务单里的 acceptance.checks 只能是这四类之一：
    http          —— 方法、URL、期望状态、JSON 断言
    openapi_diff  —— 两份明确来源的契约对比
    repo_script   —— 只允许 config/checks.yaml 注册过的脚本
    test_suite    —— 只允许 config/checks.yaml 注册过的套件

不接受任意 shell 字符串。命令一律 argv 执行，不经过 shell。
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import yaml

from .config import Config, SuiteSpec
from . import executil
from . import secrets as secret_files
from .errors import ExecutionError, SchemaError, TransportError
from .gitcmd import run
from .http_client import HttpClient
from .sanitize import clean
from .timeutil import iso

_HTTP_VERBS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
_TOKEN_RE = re.compile(r"\.([A-Za-z0-9_\-]+)|\[\s*(\d+)\s*\]|\[\s*'([^']*)'\s*\]|\[\s*\"([^\"]*)\"\s*\]")
# {env:NAME} —— URL/header 里的密钥占位，验收时从进程环境解析；任务单里只存占位不落明文。
_ENV_TOKEN_RE = re.compile(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}")


@dataclass
class CheckFailure:
    """单项验收失败的机器可读说明，供自动重试和人工修复使用。"""

    category: str
    message: str
    expected: str | None = None
    actual: str | None = None
    remediation: str | None = None
    retryable: bool = False

    def as_dict(self) -> dict:
        return {
            "category": self.category,
            "message": self.message,
            "expected": self.expected,
            "actual": self.actual,
            "remediation": self.remediation,
            "retryable": self.retryable,
        }


@dataclass
class CheckResult:
    id: str
    status: str
    started_at: str
    duration_ms: int = 0
    output: str = ""
    observed_sha: str | None = None
    severity: str = "blocking"
    failure: CheckFailure | None = None

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "status": self.status,
            "started_at": self.started_at,
            "duration_ms": self.duration_ms,
            "output": self.output,
            "observed_sha": self.observed_sha,
            "severity": self.severity,
            "failure": self.failure.as_dict() if self.failure else None,
        }


def jsonpath_get(data, path: str):
    """极简 JSONPath：$.a.b[0].c 与 $['a']['b']。找不到抛 KeyError。"""
    if not path.startswith("$"):
        raise KeyError(f"JSONPath 必须从 $ 开始: {path}")
    tokens: list[str | int] = []
    for match in _TOKEN_RE.finditer(path[1:]):
        key, index, single, double = match.groups()
        if index is not None:
            tokens.append(int(index))
        else:
            tokens.append(key or single or double or "")
    current = data
    for token in tokens:
        if isinstance(current, list) and isinstance(token, int):
            current = current[token]
        elif isinstance(current, dict):
            current = current[str(token)]
        else:
            raise KeyError(f"{path}: 无法在 {type(current).__name__} 上取 {token!r}")
    return current


class Verifier:
    def __init__(
        self,
        root: str | Path,
        config: Config,
        *,
        client: HttpClient | None = None,
        logger: Callable[[str], None] | None = None,
    ):
        self.root = Path(root)
        self.config = config
        self.client = client or HttpClient(
            timeout=config.verify_poll.request_timeout_seconds,
            deny_cidrs=config.checks.verifier.deny_cidrs,
        )
        self.log = logger or (lambda _msg: None)
        self.limit = config.checks.verifier.output_limit_chars

    # ------------------------------------------------------------------
    def run(self, task: dict, *, base_url: str | None = None, observed_sha: str | None = None) -> list[CheckResult]:
        env = self.config.env(task["acceptance"]["environment"])
        base = (base_url or env.url or "").rstrip("/")
        results: list[CheckResult] = []
        for check in task["acceptance"]["checks"]:
            self.log(f"检查 {check['id']}（{check['type']}）")
            results.append(self.run_one(check, task, base, observed_sha))
        return results

    def run_one(self, check: dict, task: dict, base_url: str, observed_sha: str | None) -> CheckResult:
        started_at = iso()
        started = time.monotonic()
        caught: Exception | None = None
        try:
            kind = check["type"]
            if kind == "http":
                status, output = self._http(check, base_url, task)
            elif kind == "openapi_diff":
                status, output = self._openapi_diff(check, base_url, task)
            elif kind == "repo_script":
                status, output = self._suite(check, task, script=True)
            elif kind == "test_suite":
                status, output = self._suite(check, task, script=False)
            else:
                status, output = "error", f"未知检查类型: {kind}"
        except Exception as exc:  # noqa: BLE001 - 单条检查失败不能拖垮整轮验收
            caught = exc
            status, output = "error", f"{type(exc).__name__}: {exc}"

        severity = check.get("severity", "blocking")
        # 先脱敏再派生 failure，避免异常文本里的凭据被复制进结构化字段。
        output = secret_files.redact_task_secrets(str(output), self.config, task)
        failure = _describe_failure(check, status, output, caught)
        # status 描述检查事实，severity 决定是否阻断，两者保持正交。
        duration = int((time.monotonic() - started) * 1000)
        result = CheckResult(
            id=check["id"],
            status=status,
            started_at=started_at,
            duration_ms=duration,
            output=clean(output, self.limit),
            observed_sha=observed_sha,
            severity=severity,
            failure=failure,
        )
        self.log(f"  → {result.status}（{duration}ms）")
        return result

    # -- http ----------------------------------------------------------
    def _http(self, check: dict, base_url: str, task: dict) -> tuple[str, str]:
        secret_bearing = _validate_secret_sink(check, "url", base_url, self.config, task)
        url = _substitute(check["url"], base_url, self.config, task)
        headers = {
            k: _substitute(v, base_url, self.config, task)
            for k, v in (check.get("headers") or {}).items()
        }
        body = check.get("body")
        if body is not None:
            body = _substitute(body, base_url, self.config, task)
        timeout = float(check.get("timeout_seconds") or self.config.verify_poll.request_timeout_seconds)
        client = self.client if client_timeout_is(self.client, timeout) else HttpClient(
            timeout=timeout, deny_cidrs=self.config.checks.verifier.deny_cidrs
        )
        resp = client.request(
            check["method"], url, headers=headers, body=body,
            max_redirects=0 if secret_bearing else 3,
        )
        shown = _display_url(check["url"], base_url)
        lines = [f"{check['method']} {shown} → HTTP {resp.status}（期望 {check['expect_status']}）"]
        if resp.status != check["expect_status"]:
            lines.append("响应体：\n" + resp.body)
            return "failed", "\n".join(lines)

        assertions = check.get("expect_jsonpath") or []
        if assertions:
            try:
                payload = resp.json()
            except ValueError:
                return "failed", "\n".join(lines + ["响应不是 JSON，无法做 JSONPath 断言"])
            for assertion in assertions:
                path = assertion["path"]
                try:
                    value = jsonpath_get(payload, path)
                except (KeyError, IndexError, TypeError) as exc:
                    if assertion.get("exists") is False:
                        lines.append(f"PASS {path} 不存在（符合断言）")
                        continue
                    lines.append(f"FAIL {path} 取值失败: {exc}")
                    return "failed", "\n".join(lines)
                if assertion.get("exists") is False:
                    lines.append(f"FAIL {path} 本应不存在，实际存在")
                    return "failed", "\n".join(lines)
                if "equals" in assertion and value != assertion["equals"]:
                    lines.append(f"FAIL {path} = {value!r}，期望 {assertion['equals']!r}")
                    return "failed", "\n".join(lines)
                if "matches" in assertion and not re.search(assertion["matches"], str(value)):
                    lines.append(f"FAIL {path} = {value!r}，不匹配 /{assertion['matches']}/")
                    return "failed", "\n".join(lines)
                lines.append(f"PASS {path} = {value!r}")
        return "passed", "\n".join(lines)

    # -- openapi -------------------------------------------------------
    def _openapi_diff(self, check: dict, base_url: str, task: dict) -> tuple[str, str]:
        secret_bearing = _validate_secret_sink(check, "actual_url", base_url, self.config, task)
        expected_path = self.root / check["expected_path"]
        if not expected_path.is_file():
            return "error", f"期望契约文件不存在: {check['expected_path']}"
        expected = _load_spec(expected_path)
        shown = _display_url(check["actual_url"], base_url)
        actual_url = _substitute(check["actual_url"], base_url, self.config, task)
        timeout = float(check.get("timeout_seconds") or self.config.verify_poll.request_timeout_seconds)
        client = self.client if client_timeout_is(self.client, timeout) else HttpClient(
            timeout=timeout, deny_cidrs=self.config.checks.verifier.deny_cidrs
        )
        resp = client.request(
            "GET", actual_url,
            headers={"Accept": "application/json, application/yaml"},
            max_redirects=0 if secret_bearing else 3,
        )
        if resp.status >= 400:
            return "failed", f"{shown} 返回 HTTP {resp.status}"
        try:
            actual = yaml.safe_load(resp.body)
        except yaml.YAMLError as exc:
            return "failed", f"实际契约无法解析: {exc}"
        problems = diff_specs(expected, actual, allow_additions=bool(check.get("allow_additions", True)))
        if problems:
            return "failed", "\n".join(problems[:40])
        return "passed", f"契约一致（{len(expected.get('paths') or {})} 个路径）"

    # -- 登记的脚本 / 套件 ----------------------------------------------
    def _suite(self, check: dict, task: dict, *, script: bool) -> tuple[str, str]:
        table = self.config.checks.repo_scripts if script else self.config.checks.test_suites
        spec: SuiteSpec | None = table.get(check["name"])
        if spec is None:
            return "error", f"检查未登记: {check['type']} {check['name']}"
        if spec.repo != check["repo"]:
            return "error", f"登记表里 {check['name']} 属于 {spec.repo}，任务单写的是 {check['repo']}"

        workdir = self._repo_dir(spec.repo)
        if workdir is None:
            return "error", f"未在 config/checks.yaml 的 verifier.repo_paths 配置 {spec.repo} 的本地路径"

        argv = list(spec.argv)
        if script:
            target = Path(argv[0])
            if not target.is_absolute():
                target = workdir / target
            if not target.is_file():
                return "error", f"脚本不存在: {target}"
            # 保留 checks.yaml 登记的固定 args（如 dev_evidence.py --suite）；
            # 只把 argv[0] 换成解析后的脚本绝对路径，其余参数原样追加。
            argv = _interpreter_for(target) + [str(target)] + list(spec.argv[1:])

        timeout = float(check.get("timeout_seconds") or spec.timeout_seconds)
        required_env = secret_files.secret_env(
            self.config,
            list(spec.required_secrets),
            task_id=task["id"],
            materialize=True,
        )
        cache_dir = self.config.checks.verifier.go_build_cache_dirs.get(spec.repo)
        if cache_dir:
            # Reuse Go compilation artifacts, not successful test results from earlier checks.
            required_env.update(GOCACHE=cache_dir, GOFLAGS="-count=1")
        result = run(
            argv,
            cwd=workdir / spec.cwd,
            timeout=timeout,
            env=required_env,
            check_env=False,
            inherit_env=False,
        )
        output = (result.stdout or "") + ("\n" + result.stderr if result.stderr else "")
        return ("passed" if result.ok else "failed"), output.strip() or f"exit {result.returncode}"

    def _repo_dir(self, repo: str) -> Path | None:
        configured = self.config.checks.verifier.repo_paths.get(repo)
        if not configured:
            return None
        path = Path(configured)
        if not path.is_absolute():
            path = self.root / path
        return path if path.is_dir() else None


def _describe_failure(
    check: dict, status: str, output: str, exc: Exception | None
) -> CheckFailure | None:
    """把自由文本输出归一成稳定的失败类别与修复提示。"""
    if status == "passed":
        return None

    category = "assertion"
    retryable = False
    if exc is not None:
        if isinstance(exc, TransportError):
            category = "environment"
            retryable = True
        elif isinstance(exc, (ExecutionError, SchemaError)):
            category = "configuration"
        else:
            category = "internal"
    elif status == "error":
        category = "configuration"

    expected: str | None = None
    actual: str | None = None
    kind = check.get("type")
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    first_line = lines[0] if lines else status
    # 验收输出里 "FAIL ..." 行才是断言失败的具体原因，它排在 HTTP 200 之后。
    # 不能拿第一行当失败原因，否则报告会写成"失败原因：HTTP 200（期望 200）"。
    fail_lines = [line for line in lines if line.startswith("FAIL ")]
    message_line = first_line
    if kind == "http" and fail_lines:
        message_line = f"{first_line}；{fail_lines[0]}"
    if kind == "http":
        expected = f"HTTP {check.get('expect_status')} 及全部 JSONPath 断言通过"
        matched = re.search(r"→ HTTP (\d+)[（(]期望 (\d+)[）)]", output)
        if matched and matched.group(1) != matched.group(2):
            # 状态码本身就不对，报告 HTTP 实际值（旧逻辑在这里也会误报成通过行）。
            actual = f"HTTP {matched.group(1)}（期望 {matched.group(2)}）"
        elif fail_lines:
            # 状态码通过但 JSONPath 断言挂了：报告真正失败的断言。
            actual = fail_lines[0]
        else:
            actual = first_line
    elif kind == "openapi_diff":
        expected = "实际 OpenAPI 与固定契约兼容"
        actual = fail_lines[0] if fail_lines else first_line
    elif kind in ("repo_script", "test_suite"):
        expected = "登记的检查命令退出码为 0"
        actual = first_line

    if category == "environment":
        remediation = "确认验收环境、DNS 和网络可达后重试 deliver；该异常不会判定任务失败"
    elif category == "configuration":
        remediation = "修正验收项或 verifier 本机配置后重新验收"
    elif category == "internal":
        remediation = "查看验收日志并修复验收器异常后重试"
    elif check.get("severity") == "warning":
        remediation = "确认该警告可接受；若必须阻断交付，请将 severity 调整为 blocking"
    else:
        remediation = "根据期望值与实际值修复实现或验收契约后重新验收"

    return CheckFailure(
        category=category,
        message=clean(message_line, 1000),
        expected=clean(expected, 1000) if expected else None,
        actual=clean(actual, 1000) if actual else None,
        remediation=remediation,
        retryable=retryable,
    )


def client_timeout_is(client: HttpClient, timeout: float) -> bool:
    return abs(float(getattr(client, "timeout", 0)) - float(timeout)) < 1e-6


def _url_origin(value: str) -> tuple[str, str, int] | None:
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return parts.scheme, parts.hostname.lower(), port


def _validate_secret_sink(
    check: dict, url_field: str, base_url: str, config: Config, task: dict
) -> bool:
    """密钥型 HTTP 只能发往环境 base_url 同源，且 ref 绑定须由本机批准。"""
    placeholder_names, _registered = secret_files.requirement_usage(
        {"acceptance": {"checks": [check]}}, config
    )
    if not placeholder_names:
        return False
    if not base_url:
        raise SchemaError("含密钥占位的 HTTP/OpenAPI 检查必须配置 environment base_url")
    raw_url = check.get(url_field)
    suffix = (
        raw_url[len("{base_url}"):]
        if isinstance(raw_url, str) and raw_url.startswith("{base_url}")
        else None
    )
    if suffix is None or (suffix and suffix[0] not in "/?#"):
        raise SchemaError("含密钥占位的 HTTP/OpenAPI URL 必须使用 {base_url} 同源 URL")
    for env_name in sorted(placeholder_names):
        ref = _requirement_ref(task, env_name)
        secret_files.normalize_requirement_for_config(
            {"ref": ref, "env": env_name}, config, where="HTTP/OpenAPI 密钥绑定"
        )
        if not secret_files.binding_allowed(config, ref, env_name, task_id=task.get("id")):
            raise SchemaError(
                f"HTTP/OpenAPI 密钥绑定 {env_name} → {ref} 未在本机 secrets.bindings 授权"
            )
    actual_url = _substitute(raw_url, base_url, config, task)
    if _url_origin(actual_url) != _url_origin(base_url):
        raise SchemaError("含密钥占位的 HTTP/OpenAPI URL 必须与 environment base_url 同源")
    return True


_SECRET_CACHE: dict[str, str] = {}


def _secret_file_candidates(name: str) -> list[Path]:
    """`DOCS_API_KEY` → secrets/docs-api-key.txt（也接受下划线命名）。

    从 cwd 和模块位置向上找 `secrets/`，覆盖 app/ 工作目录和仓库根两种启动方式。
    """
    stems = [name.lower().replace("_", "-"), name.lower()]
    roots: list[Path] = []
    try:
        roots.append(Path.cwd())
    except OSError:
        pass
    here = Path(__file__).resolve()
    roots.extend(here.parents[:4])
    seen: set[Path] = set()
    out: list[Path] = []
    for root in roots:
        for base in (root / "secrets", root.parent / "secrets"):
            if base in seen:
                continue
            seen.add(base)
            for stem in stems:
                out.append(base / f"{stem}.txt")
    return out


def _secret_from_file(name: str) -> str:
    if name in _SECRET_CACHE:
        return _SECRET_CACHE[name]
    for path in _secret_file_candidates(name):
        try:
            if not path.is_file():
                continue
            value = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if value:
            _SECRET_CACHE[name] = value
            return value
    return ""


#: verifier 的 {env:DOCS_API_KEY} 与配置里的 OPENAPI_API_KEY 是同一把 key。
def _requirement_ref(task: dict | None, env_name: str) -> str:
    for item in (task or {}).get("required_secrets") or []:
        if isinstance(item, dict) and item.get("env") == env_name:
            return item.get("ref") or secret_files.canonical_name(env_name)
    # 旧任务没有固化映射时，与 collect_requirements 的自动发现规则一致。
    return secret_files.canonical_name(env_name)


def _resolve_env(name: str, config: "Config | None" = None, task: dict | None = None) -> str:
    """使用与 create preflight 相同的 resolver；保留旧目录回退兼容独立调用。"""
    if config is not None:
        ref = _requirement_ref(task, name)
        task_id = (task or {}).get("id")
        if task_id:
            if secret_files.provisioned_binding_allowed(config, task_id, ref, name):
                return secret_files.task_secret(config, task_id, ref)
            configured = secret_files.snapshot_task_secret(config, task_id, ref, name)
        else:
            configured = secret_files.resolve_secret(config, name, ref=ref)
        if configured:
            return configured
    else:
        value = os.environ.get(name)
        if value:
            return value
    return _secret_from_file(name)


def _substitute(
    text: str,
    base_url: str,
    config: "Config | None" = None,
    task: dict | None = None,
) -> str:
    out = text.replace("{base_url}", base_url) if base_url else text

    def _env(match: re.Match) -> str:
        name = match.group(1)
        value = _resolve_env(name, config, task)
        if not value:
            raise ExecutionError(f"环境变量 {name} 未配置，无法解析占位 {match.group(0)}")
        return value

    return _ENV_TOKEN_RE.sub(_env, out)


def _display_url(text: str, base_url: str) -> str:
    """输出里只展开 {base_url}，{env:*} 保持占位——密钥不落任务单。"""
    return text.replace("{base_url}", base_url) if base_url else text


def _interpreter_for(path: Path) -> list[str]:
    suffix = path.suffix.lower()
    if suffix == ".sh":
        bash = executil.resolve_git_bundled("bash")
        if bash is None:
            raise ExecutionError(
                "找不到 bash：运行 .sh 检查脚本需要 Git Bash（Windows 上随 Git for Windows 附带）"
                "或 PATH 里的 bash"
            )
        return [bash]
    if suffix == ".py":
        return [sys.executable or "python3"]
    if suffix in (".js", ".mjs", ".cjs"):
        return ["node"]
    if not os.access(path, os.X_OK):
        return ["bash"]
    return []


def _load_spec(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ExecutionError(f"契约文件不是对象: {path}")
    return data


def diff_specs(expected: dict, actual: dict, *, allow_additions: bool = True) -> list[str]:
    """比 paths / operations / parameters / responses。期望是下界，实际不得缺。"""
    problems: list[str] = []
    expected_paths = expected.get("paths") or {}
    actual_paths = actual.get("paths") or {}

    for path, expected_ops in expected_paths.items():
        if path not in actual_paths:
            problems.append(f"缺少路径 {path}")
            continue
        actual_ops = actual_paths[path] or {}
        for method, expected_op in (expected_ops or {}).items():
            if method.lower() not in _HTTP_VERBS:
                continue
            if method.lower() not in {k.lower() for k in actual_ops}:
                problems.append(f"缺少接口 {method.upper()} {path}")
                continue
            actual_op = next(v for k, v in actual_ops.items() if k.lower() == method.lower())
            problems.extend(_diff_operation(path, method, expected_op or {}, actual_op or {}, expected, actual))

    if not allow_additions:
        for path, actual_ops in actual_paths.items():
            if path not in expected_paths:
                problems.append(f"出现未在契约中的路径 {path}")
                continue
            for method in actual_ops:
                if method.lower() not in _HTTP_VERBS:
                    continue
                if method.lower() not in {k.lower() for k in (expected_paths[path] or {})}:
                    problems.append(f"出现未在契约中的接口 {method.upper()} {path}")
    return problems


def _diff_operation(
    path: str, method: str, expected: dict, actual: dict,
    expected_root: dict | None = None, actual_root: dict | None = None,
) -> list[str]:
    problems: list[str] = []
    expected_params = {(p.get("name"), p.get("in")) for p in expected.get("parameters") or []}
    actual_params = {(p.get("name"), p.get("in")) for p in actual.get("parameters") or []}
    for name, location in sorted(expected_params - actual_params, key=lambda x: (str(x[0]), str(x[1]))):
        problems.append(f"{method.upper()} {path} 缺少参数 {name}（in={location}）")

    # YAML can represent a response code as an integer; JSON always uses strings.
    expected_responses = {str(code): response for code, response in (expected.get("responses") or {}).items()}
    actual_responses = {str(code): response for code, response in (actual.get("responses") or {}).items()}
    # Compare exact status and media keys: default/2XX, another status, or an
    # alternate representation cannot satisfy an explicitly expected response.
    for code, response in sorted(expected_responses.items()):
        if code not in actual_responses:
            problems.append(f"{method.upper()} {path} 缺少响应码 {code}")
            continue
        expected_content = _resolved_content(response, expected_root)
        actual_content = _resolved_content(actual_responses[code], actual_root)
        for media_type, media in sorted(expected_content.items()):
            if media_type not in actual_content:
                problems.append(f"{method.upper()} {path} 响应 {code} 缺少媒体类型 {media_type}")
                continue
            expected_props = _media_props(media, expected_root)
            actual_props = _media_props(actual_content[media_type], actual_root)
            for name in sorted(expected_props - actual_props):
                problems.append(f"{method.upper()} {path} 响应缺少字段 {name}（{code} {media_type}）")

    # requestBody 也是契约的一部分：只声明响应、不校验请求，会让"少传了字段"的
    # 后端实现蒙混过关。期望为空时不校验（保持向后兼容：老契约只写响应）。
    expected_req = _resolved_content(expected.get("requestBody"), expected_root)
    actual_req = _resolved_content(actual.get("requestBody"), actual_root)
    for media_type, media in sorted(expected_req.items()):
        if media_type not in actual_req:
            problems.append(f"{method.upper()} {path} 请求缺少媒体类型 {media_type}")
            continue
        expected_props = _media_props(media, expected_root)
        actual_props = _media_props(actual_req[media_type], actual_root)
        for name in sorted(expected_props - actual_props):
            problems.append(f"{method.upper()} {path} 请求缺少字段 {name}（{media_type}）")
    return problems


def _resolved_content(entry, root: dict | None) -> dict:
    """Resolve local Response or Request Body Object references before reading media types."""
    seen = set()
    while isinstance(entry, dict) and "$ref" in entry:
        ref = entry["$ref"]
        if not isinstance(ref, str) or ref in seen:
            break
        seen.add(ref)
        target = _local_reference(ref, root)
        if target is None:
            break
        entry = target
    return (entry.get("content") or {}) if isinstance(entry, dict) else {}


def _media_props(media, root: dict | None = None) -> set[str]:
    props: set[str] = set()
    _collect_props((media or {}).get("schema"), props, root, recursive=True)
    return props


def _local_reference(ref: str, root: dict | None) -> dict | None:
    if not ref.startswith("#/") or root is None:
        return None
    target: object = root
    for token in ref[2:].split("/"):
        token = token.replace("~1", "/").replace("~0", "~")
        if not isinstance(target, dict) or token not in target:
            return None
        target = target[token]
    return target if isinstance(target, dict) else None


def _collect_props(
    schema_obj, props: set[str], root: dict | None = None, _seen: frozenset[str] = frozenset(),
    *, recursive: bool = False, _prefix: str = "",
) -> None:
    """收集 schema 字段：properties + allOf/oneOf/anyOf 组合 + 本地 $ref 组件。

    统一响应壳常写成 ``allOf: [$ref ApiResponse, {data: ...}]``，``code`` 等字段
    藏在 ``components.schemas.ApiResponse`` 里；不展开 $ref 会误判「缺少字段 code」。
    只解析文档内本地引用 ``#/...``，不带 root（旧调用）时行为与之前一致。

    ``recursive=True`` 时，嵌套对象的字段以点号路径收集（如 ``data.facets``），
    使 ``data.properties`` 下的真实业务字段也进入比对；默认 False 保持历史行为
    （只收当前层字段名），兼容不带 root 的旧调用。
    """
    if not isinstance(schema_obj, dict):
        return
    for name, sub_schema in (schema_obj.get("properties") or {}).items():
        props.add(f"{_prefix}{name}" if _prefix else name)
        if recursive:
            _collect_props(sub_schema, props, root, _seen, recursive=True, _prefix=f"{_prefix}{name}.")
    for key in ("allOf", "oneOf", "anyOf"):
        for sub in schema_obj.get(key) or []:
            _collect_props(sub, props, root, _seen, recursive=recursive, _prefix=_prefix)
    # items：数组元素的 schema 也要递归，否则 list[].name 这类字段会漏检。
    if recursive and isinstance(schema_obj.get("items"), dict):
        _collect_props(schema_obj["items"], props, root, _seen, recursive=True, _prefix=f"{_prefix}[]")
    ref = schema_obj.get("$ref")
    if isinstance(ref, str) and ref not in _seen and (target := _local_reference(ref, root)) is not None:
        _collect_props(target, props, root, _seen | {ref}, recursive=recursive, _prefix=_prefix)


def summarize(results: list[CheckResult]) -> str:
    lines = []
    for result in results:
        label = (
            "WARNING"
            if result.status != "passed" and result.severity == "warning"
            else result.status.upper()
        )
        lines.append(f"[{label:<7}] {result.id}  ({result.duration_ms}ms)")
        if result.status != "passed" and result.output:
            for line in result.output.splitlines()[:20]:
                lines.append("    " + line)
    return "\n".join(lines)


def checks_summary_json(results: list[CheckResult]) -> str:
    return json.dumps([r.as_dict() for r in results], ensure_ascii=False)
