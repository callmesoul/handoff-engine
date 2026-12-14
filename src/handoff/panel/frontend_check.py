"""On-demand, non-delivering probes of the local frontend notification path."""

from __future__ import annotations

from http.client import HTTPException
from ipaddress import ip_address
from urllib.parse import urlsplit

from ..config import NotificationConfig
from ..dsh_bridge import bridge_token, discover_bridge
from ..errors import HandoffError
from ..http_client import HttpClient, Response
from ..timeutil import iso

_SOURCES = {"config": "本机显式配置", "endpoint": "插件自动发布", "env": "DSH_WEB_URL"}
_NETWORK_ERRORS = (HandoffError, HTTPException, OSError, ValueError)


def _json_object(response: Response) -> dict:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ip_address(host or "").is_loopback
    except ValueError:
        return False


def _bridge_http_error(status: int, *, token_rejected: bool = False) -> str:
    if status == 401:
        if token_rejected:
            return "桥接插件拒绝了令牌（HTTP 401）；请核对前端和插件是否使用同一个令牌。"
        return "DSH 在桥接插件之前拦截了请求（HTTP 401）；请检查升级后的桥接插件路由鉴权。"
    if status == 403:
        return "桥接拒绝本机探测（HTTP 403）；请检查桥接的回环访问配置。"
    if status in (404, 405):
        return f"桥接路由不可用（HTTP {status}）；请确认插件已启用，并在需要时重启 DSH。"
    return f"桥接返回 HTTP {status}；请检查插件状态。"


def check_frontend(config: NotificationConfig) -> dict:
    """Check actual HTTP behavior, not just the presence of port/token files."""
    client = HttpClient(timeout=3, allow_private=True, retries=0, use_proxy=False)
    checks: list[dict[str, str]] = []

    def record(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})

    listener = "前端完成通知监听"
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(config.listen_host, config.listen_host)
    address = f"[{host}]" if ":" in host else host
    target = f"{address}:{config.listen_port}"
    try:
        response = client.request("GET", f"http://{target}/healthz", max_redirects=0)
    except _NETWORK_ERRORS:
        record(listener, "fail", f"无法连接 {target}；请确认 frontend-listener 正在运行且监听地址与配置一致。")
    else:
        if response.status == 200 and _json_object(response).get("ok") is True:
            record(listener, "ok", f"{target} 正常响应健康检查。")
        else:
            record(listener, "fail", f"{target} 未返回有效的通知监听健康响应（HTTP {response.status}）。")

    try:
        found = discover_bridge(config.dsh_bridge_url)
        url = urlsplit(found.url)
        if not _loopback(url.hostname) or not url.path.endswith("/prompt") or url.query or url.fragment:
            raise ValueError("not a local prompt endpoint")
        if url.port == 0:  # accessing .port also rejects a malformed port
            raise ValueError("invalid port")
    except (HandoffError, ValueError):
        record("DSH 桥接地址", "fail", "未找到有效的本机桥接地址；请确认 dsh-handoff-bridge 已启用且 DSH 已启动。")
        record("DSH 桥接健康", "skip", "缺少可用的桥接地址。")
        record("DSH 投递鉴权", "skip", "缺少可用的桥接地址。")
    else:
        record("DSH 桥接地址", "ok", f"{url.netloc}（{_SOURCES[found.source]}）。")
        label = "DSH 桥接健康"
        health_url = found.url.removesuffix("/prompt") + "/health"
        try:
            response = client.request("GET", health_url, headers={"Accept": "application/json"}, max_redirects=0)
        except _NETWORK_ERRORS:
            record(label, "fail", "无法连接 DSH 桥接；请确认 DSH 正在运行，插件已发布当前端口。")
        else:
            data = _json_object(response)
            if (response.status == 200 and data.get("ok") is True
                    and data.get("name") == "dsh-handoff-bridge" and data.get("path") == url.path):
                record(label, "ok", "桥接插件正常响应，投递路径匹配。")
            elif response.status == 200:
                record(label, "fail", "收到 HTTP 200，但不是预期的桥接健康响应；请确认插件加载到当前 DSH。")
            else:
                record(label, "fail", _bridge_http_error(response.status))
        status, detail = _prompt_auth(client, found.url, config.dsh_bridge_token_env)
        record("DSH 投递鉴权", status, detail)

    return {"ok": all(check["status"] == "ok" for check in checks), "checked_at": iso(), "checks": checks}


def _prompt_auth(client: HttpClient, url: str, token_env: str | None) -> tuple[str, str]:
    try:
        token = bridge_token(token_env)
    except (HandoffError, ValueError):
        return "fail", "读不到桥接令牌；请检查前端的令牌文件或环境变量。"
    try:
        # The plugin authenticates first and then rejects the missing sessionId.
        # Never send a real session ID, request ID or prompt text from this probe.
        response = client.request(
            "POST", url, headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            body="{}", max_redirects=0,
        )
    except _NETWORK_ERRORS:
        return "fail", "无法完成桥接投递鉴权请求；请检查 DSH 是否正在运行及令牌配置。"
    error = _json_object(response).get("error")
    if response.status == 400 and error == "sessionId is required":
        return "ok", "实际投递路由接受令牌；测试未指定会话，不会入队。"
    if response.status in (400, 200):
        return "fail", f"投递路由未返回预期的空请求校验结果（HTTP {response.status}），无法确认鉴权。"
    return "fail", _bridge_http_error(response.status, token_rejected=error == "unauthorized")
