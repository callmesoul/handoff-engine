"""Exercise the frontend's read-only probes over local HTTP."""

import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from handoff.config import NotificationConfig
from handoff.panel.frontend_check import check_frontend


HEALTH = "/v1/handoff/dsh/health"
PROMPT = "/v1/handoff/dsh/prompt"
TOKEN = "probe-test-token"


@pytest.fixture
def local_endpoints(monkeypatch):
    replies = {
        "/healthz": (200, '{"ok":true}'),
        HEALTH: (200, json.dumps({"ok": True, "name": "dsh-handoff-bridge", "path": PROMPT})),
        PROMPT: (400, '{"error":"sessionId is required"}'),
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
        config = NotificationConfig(
            listen_host="0.0.0.0",
            listen_port=port,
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
    assert [item["status"] for item in result["checks"]] == ["ok"] * 4
    assert requests == [
        ("GET", "/healthz", None, b""),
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
    assert result["checks"][2]["status"] == "ok"
    assert result["checks"][3]["status"] == "fail"
    assert diagnosis in result["checks"][3]["detail"]


def test_checks_other_steps_when_listener_or_health_response_is_invalid(local_endpoints):
    config, replies, _ = local_endpoints
    replies["/healthz"] = (503, "not ready")
    replies[HEALTH] = (200, '{"ok": true}')

    result = check_frontend(config)
    assert result["ok"] is False
    assert [item["status"] for item in result["checks"]] == ["fail", "ok", "fail", "ok"]


def test_does_not_follow_prompt_redirect_with_secret(local_endpoints):
    config, replies, requests = local_endpoints
    replies[PROMPT] = (307, "/returned-by-server")

    result = check_frontend(config)
    assert result["ok"] is False
    assert [path for _, path, _, _ in requests] == ["/healthz", HEALTH, PROMPT]
    assert TOKEN not in str(result)


def test_skips_unusable_bridge_address(local_endpoints):
    config, _, requests = local_endpoints
    result = check_frontend(replace(config, dsh_bridge_url=f"http://example.com{PROMPT}"))

    assert result["ok"] is False
    assert [item["status"] for item in result["checks"]] == ["ok", "fail", "skip", "skip"]
    assert [path for _, path, _, _ in requests] == ["/healthz"]
