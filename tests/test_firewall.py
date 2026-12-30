"""Rule evaluation for the frontend listener firewall self-check."""

from ipaddress import ip_network

import pytest

from handoff.config import NotificationConfig
from handoff.firewall import (
    FirewallProbeError,
    FirewallRule,
    FirewallSnapshot,
    check_inbound,
    evaluate_rules,
)
from handoff.panel.frontend_check import _advertised_check

SOURCES = (ip_network("192.168.10.177/32"), ip_network("192.168.10.218/32"))


def rule(**overrides):
    values = dict(
        name="handoff-allow",
        enabled=True,
        direction="Inbound",
        action="Allow",
        protocol="TCP",
        local_ports=("8789",),
        remote_addresses=("192.168.10.0/255.255.255.0",),
        local_addresses=("Any",),
        profiles=("Any",),
        program="",
    )
    values.update(overrides)
    return FirewallRule(**values)


def evaluate(*rules, **kwargs):
    defaults = dict(
        port=8789,
        sources=SOURCES,
        profiles=frozenset({"PRIVATE", "PUBLIC"}),
        local_ip="192.168.10.218",
        default_inbound="Block",
    )
    defaults.update(kwargs)
    return evaluate_rules(rules, **defaults)


def test_allows_when_lan_rule_covers_every_source():
    status, detail = evaluate(rule())

    assert status == "ok"
    assert "已放行 TCP 8789 入站" in detail
    assert "192.168.10.177/32、192.168.10.218/32" in detail
    assert "handoff-allow" in detail


def test_fails_when_allow_rule_does_not_cover_every_source():
    status, detail = evaluate(rule(remote_addresses=("192.168.10.177/32",)))

    assert status == "fail"
    assert "来源范围" in detail
    assert "192.168.10.218/32" in detail


def test_fails_when_allow_rule_is_disabled():
    status, detail = evaluate(rule(enabled=False))

    assert status == "fail"
    assert "未启用" in detail


def test_numeric_profile_mask_is_matched_against_active_profiles():
    status, _ = evaluate(rule(profiles=("2",)), profiles=frozenset({"PRIVATE"}))
    assert status == "ok"

    status, detail = evaluate(rule(profiles=("4",)), profiles=frozenset({"PRIVATE"}))
    assert status == "fail"
    assert "配置文件" in detail


def test_system_default_rules_do_not_override_allow_rule():
    default_block = rule(
        name="MPSSVC_DEFAULT_RULE_INBOUND_PUBLIC_{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}",
        action="Block",
        remote_addresses=("Any",),
        local_ports=("Any",),
        protocol="Any",
        profiles=("4",),
    )

    status, detail = evaluate(default_block, rule())

    assert status == "ok"
    assert "handoff-allow" in detail


def test_explicit_block_rule_wins_over_allow_rule():
    blocker = rule(
        name="block-lan",
        action="Block",
        remote_addresses=("Any",),
        local_ports=("Any",),
        protocol="Any",
    )

    status, detail = evaluate(blocker, rule())

    assert status == "fail"
    assert "阻止规则（block-lan）" in detail
    assert "192.168.10.177/32" in detail


def test_fails_when_no_rule_allows_the_port():
    status, detail = evaluate()

    assert status == "fail"
    assert "未找到放行 TCP 8789 入站的本机防火墙规则" in detail


def test_default_allow_policy_passes_without_rules():
    status, detail = evaluate(default_inbound="Allow")

    assert status == "ok"
    assert "默认允许入站" in detail


def test_loopback_listener_needs_no_firewall_rule():
    config = NotificationConfig(listen_host="127.0.0.1", listen_port=8789)

    status, detail = check_inbound(config, platform="wsl")

    assert status == "ok"
    assert "无需防火墙" in detail


def test_loopback_listener_with_lan_completion_url_fails():
    config = NotificationConfig(
        listen_host="127.0.0.1",
        listen_port=8789,
        completion_url="http://192.168.10.218:8789/v1/handoff/completed",
    )

    status, detail = check_inbound(config, platform="wsl")

    assert status == "fail"
    assert "只监听回环地址" in detail


def test_lan_listener_requires_allowed_cidrs():
    config = NotificationConfig(listen_host="0.0.0.0", listen_port=8789)

    status, detail = check_inbound(config, platform="wsl")

    assert status == "fail"
    assert "未配置 allowed_cidrs" in detail


def test_unsupported_platform_skips_with_manual_instruction():
    config = NotificationConfig(
        listen_host="0.0.0.0",
        listen_port=8789,
        allowed_cidrs=("192.168.10.0/24",),
    )

    status, detail = check_inbound(config, platform="other")

    assert status == "skip"
    assert "请手动确认已放行 TCP 8789 入站" in detail


def test_probe_error_skips_with_reason(monkeypatch):
    config = NotificationConfig(
        listen_host="0.0.0.0",
        listen_port=8789,
        allowed_cidrs=("192.168.10.0/24",),
    )

    def fail(_platform, _port):
        raise FirewallProbeError("读取规则超时（15 秒）")

    monkeypatch.setattr("handoff.firewall._probe", fail)

    status, detail = check_inbound(config, platform="wsl")

    assert status == "skip"
    assert "读取规则超时（15 秒）" in detail


def test_check_inbound_uses_probe_snapshot(monkeypatch):
    config = NotificationConfig(
        listen_host="0.0.0.0",
        listen_port=8789,
        allowed_cidrs=("192.168.10.177/32", "192.168.10.218/32"),
        completion_url="http://192.168.10.218:8789/v1/handoff/completed",
    )
    snapshot = FirewallSnapshot(
        rules=(rule(profiles=("0",)),),
        profiles=frozenset({"PRIVATE", "PUBLIC"}),
        default_inbound="Block",
    )
    monkeypatch.setattr("handoff.firewall._probe", lambda _platform, _port: snapshot)

    status, detail = check_inbound(config, platform="wsl")

    assert status == "ok"
    assert "handoff-allow" in detail


class _Response:
    status = 200

    def json(self):
        return {"ok": True}


class _Client:
    def __init__(self):
        self.urls = []

    def request(self, method, url, **_kwargs):
        self.urls.append((method, url))
        return _Response()


def test_advertised_check_probes_completion_address():
    config = NotificationConfig(
        listen_host="0.0.0.0",
        listen_port=8789,
        completion_url="http://192.168.10.218:8789/v1/handoff/completed",
    )
    client = _Client()

    status, detail = _advertised_check(client, config)

    assert status == "ok"
    assert "192.168.10.218:8789" in detail
    assert client.urls == [("GET", "http://192.168.10.218:8789/healthz")]


def test_advertised_check_rejects_port_mismatch():
    config = NotificationConfig(
        listen_host="0.0.0.0",
        listen_port=8789,
        completion_url="http://192.168.10.218:8790/v1/handoff/completed",
    )

    status, detail = _advertised_check(_Client(), config)

    assert status == "fail"
    assert "与监听端口 8789 不一致" in detail


def test_advertised_check_rejects_lan_url_on_loopback_listener():
    config = NotificationConfig(
        listen_host="127.0.0.1",
        listen_port=8789,
        completion_url="http://192.168.10.218:8789/v1/handoff/completed",
    )

    status, detail = _advertised_check(_Client(), config)

    assert status == "fail"
    assert "只监听回环地址" in detail
