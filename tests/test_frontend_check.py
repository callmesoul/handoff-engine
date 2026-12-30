"""Exercise the frontend's read-only probes over local HTTP."""

import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from handoff.config import NotificationConfig
from handoff.errors import TransportError
from handoff.firewall import FirewallRule, FirewallSnapshot
from handoff.panel.frontend_check import _backend_checks, check_frontend


HEALTH = "/v1/handoff/dsh/health"
PROMPT = "/v1/handoff/dsh/prompt"
TOKEN = "probe-test-token"


@pytest.fixture
def local_endpoints(monkeypatch):
    replies = {
        "/healthz": (200, '{"ok":true}'),
        HEALTH: (200, json.dumps({"ok": True, "name": "dsh-handoff-bridge", "path": PROMPT})),
        PROMPT: (400, '{"error":"sessionId is required"}'),
        "/v1/handoff/wake": (401, json.dumps({"ok": False, "error": "通知签名无效"})),
    }
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.respond()

        def do_POST(self):
            self.respond()

        def respond(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            requests.append((self.command, self.path, self.headers.get("Authorization"), body))
            status, text = replies.get(self.path, (404, "not found"))
            self.send_response(status)
            if status == 307:
                self.send_header("Location", text)
                text = ""
            self.end_headers()
            self.wfile.write(text.encode())

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_port
        monkeypatch.setenv("TEST_HANDOFF_TOKEN", TOKEN)
        monkeypatch.setattr("handoff.firewall.detect_platform", lambda: "wsl")
        monkeypatch.setattr(
            "handoff.firewall._probe",
            lambda platform, target_port: FirewallSnapshot(
                rules=(
                    FirewallRule(
                        name="test-allow",
                        enabled=True,
                        direction="Inbound",
                        action="Allow",
                        protocol="TCP",
                        local_ports=(str(target_port),),
                        remote_addresses=("127.0.0.1/32",),
                        local_addresses=("Any",),
                        profiles=("Any",),
                    ),
                ),
                profiles=frozenset({"PRIVATE"}),
                default_inbound="Block",
            ),
        )
        config = NotificationConfig(
            listen_host="0.0.0.0",
            listen_port=port,
            allowed_cidrs=("127.0.0.1/32",),
            url=f"http://127.0.0.1:{port}/v1/handoff/wake",
            dsh_bridge_url=f"http://127.0.0.1:{port}{PROMPT}",
            dsh_bridge_token_env="TEST_HANDOFF_TOKEN",
        )
        try:
            yield config, replies, requests
        finally:
            server.shutdown()
            thread.join()


def test_checks_real_prompt_auth_without_sending_a_session_or_prompt(local_endpoints, monkeypatch):
    config, _, requests = local_endpoints
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("no_proxy", "")
    result = check_frontend(config)

    assert result["ok"] is True
    assert [item["status"] for item in result["checks"]] == ["ok"] * 7
    assert [item["name"] for item in result["checks"]] == [
        "前端完成通知监听", "防火墙入站放行", "后端服务", "后端唤醒鉴权",
        "DSH 桥接地址", "DSH 桥接健康", "DSH 投递鉴权",
    ]
    assert requests == [
        ("GET", "/healthz", None, b""),
        ("GET", "/healthz", None, b""),
        ("POST", "/v1/handoff/wake", None, b"{}"),
        ("GET", HEALTH, None, b""),
        ("POST", PROMPT, f"Bearer {TOKEN}", b"{}"),
    ]
    assert TOKEN not in str(result)


@pytest.mark.parametrize(("response", "diagnosis"), [
    ((401, "unauthorized"), "在桥接插件之前拦截"),
    ((401, '{"error":"unauthorized"}'), "插件拒绝了令牌"),
    ((200, "<html>DSH Web</html>"), "无法确认鉴权"),
    ((400, '{"error":"different validation"}'), "无法确认鉴权"),
])
def test_diagnoses_prompt_failures(local_endpoints, response, diagnosis):
    config, replies, _ = local_endpoints
    replies[PROMPT] = response

    result = check_frontend(config)
    assert result["ok"] is False
    assert result["checks"][5]["status"] == "ok"
    assert result["checks"][6]["status"] == "fail"
    assert diagnosis in result["checks"][6]["detail"]


def test_checks_other_steps_when_listener_or_health_response_is_invalid(local_endpoints):
    config, replies, _ = local_endpoints
    replies["/healthz"] = (503, "not ready")
    replies[HEALTH] = (200, '{"ok": true}')

    result = check_frontend(config)
    assert result["ok"] is False
    assert [item["status"] for item in result["checks"]] == [
        "fail", "ok", "fail", "ok", "ok", "fail", "ok",
    ]


def test_does_not_follow_prompt_redirect_with_secret(local_endpoints):
    config, replies, requests = local_endpoints
    replies[PROMPT] = (307, "/returned-by-server")

    result = check_frontend(config)
    assert result["ok"] is False
    assert [path for _, path, _, _ in requests] == [
        "/healthz", "/healthz", "/v1/handoff/wake", HEALTH, PROMPT,
    ]
    assert TOKEN not in str(result)


def test_skips_unusable_bridge_address(local_endpoints):
    config, _, requests = local_endpoints
    result = check_frontend(replace(config, dsh_bridge_url=f"http://example.com{PROMPT}"))

    assert result["ok"] is False
    assert [item["status"] for item in result["checks"]] == [
        "ok", "ok", "ok", "ok", "fail", "skip", "skip",
    ]
    assert [path for _, path, _, _ in requests] == [
        "/healthz", "/healthz", "/v1/handoff/wake",
    ]


class _Reply:
    def __init__(self, status, body="{}", *, fail=False):
        self.status = status
        self.body = body
        self.fail = fail

    def json(self):
        return json.loads(self.body)


class _FakeClient:
    def __init__(self, replies):
        self.replies = replies
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs.get("body")))
        reply = self.replies[url]
        if reply.fail:
            raise TransportError(f"请求失败 {url}: connection refused")
        return reply


WAKE = "http://192.168.10.177:8788/v1/handoff/wake"
HEALTHZ = "http://192.168.10.177:8788/healthz"


def _backend_config():
    return NotificationConfig(url=WAKE, listen_host="0.0.0.0", listen_port=8789, allowed_cidrs=("192.168.10.0/24",))


def test_backend_checks_report_unreachable_backend_without_wake_probe():
    client = _FakeClient({
        HEALTHZ: _Reply(0, fail=True),
    })

    checks = _backend_checks(client, _backend_config())

    assert [name for name, _, _ in checks] == ["后端服务", "后端唤醒鉴权"]
    assert checks[0][1] == "fail"
    assert "无法连接后端服务" in checks[0][2]
    assert "192.168.10.177:8788" in checks[0][2]
    assert checks[1][1] == "skip"
    assert [call[1] for call in client.calls] == [HEALTHZ]


def test_backend_checks_pass_with_healthy_listener_and_signed_wake():
    client = _FakeClient({
        HEALTHZ: _Reply(200, '{"ok":true}'),
        WAKE: _Reply(401, '{"ok":false,"error":"通知签名无效"}'),
    })

    checks = _backend_checks(client, _backend_config())

    assert [status for _, status, _ in checks] == ["ok", "ok"]
    assert "192.168.10.177:8788" in checks[0][2]
    assert "强制签名校验" in checks[1][2]
    assert client.calls == [
        ("GET", HEALTHZ, None),
        ("POST", WAKE, "{}"),
    ]


def test_backend_checks_diagnose_wake_redirected_to_unrelated_service():
    client = _FakeClient({
        HEALTHZ: _Reply(200, "<html>other</html>"),
        WAKE: _Reply(404, "not found"),
    })

    checks = _backend_checks(client, _backend_config())

    assert checks[0][1] == "fail"
    assert "不是 Handoff 后端的健康响应" in checks[0][2]
    assert checks[1][1] == "fail"
    assert "唤醒路由不可用（HTTP 404）" in checks[1][2]


def test_backend_checks_fail_when_wake_accepts_unsigned_request():
    client = _FakeClient({
        HEALTHZ: _Reply(200, '{"ok":true}'),
        WAKE: _Reply(202, '{"ok":true,"task_id":"x"}'),
    })

    checks = _backend_checks(client, _backend_config())

    assert checks[1][1] == "fail"
    assert "接受了未签名请求" in checks[1][2]


def test_backend_checks_explain_when_frontend_not_in_backend_allowed_cidrs():
    client = _FakeClient({
        HEALTHZ: _Reply(200, '{"ok":true}'),
        WAKE: _Reply(401, '{"ok":false,"error":"来源地址 192.168.10.218 不在允许网段"}'),
    })

    checks = _backend_checks(client, _backend_config())

    assert checks[1][1] == "fail"
    assert "allowed_cidrs" in checks[1][2]
    assert "192.168.10.218" in checks[1][2]


def test_backend_checks_fail_without_configured_backend():
    config = replace(_backend_config(), url=None)

    checks = _backend_checks(_FakeClient({}), config)

    assert [(name, status) for name, status, _ in checks] == [("后端服务", "fail")]
    assert "未配置 notifications.url" in checks[0][2]
