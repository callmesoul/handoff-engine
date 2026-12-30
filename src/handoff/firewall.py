"""Read-only inspection of host firewall rules for the frontend listener.

The panel runs on the same machine as the listener.  Whether a backend on the
LAN can reach the listener depends on the host firewall (Windows Firewall and,
for WSL mirrored networking, the Hyper-V firewall).  Probing 127.0.0.1 or the
machine's own LAN address never traverses inbound rules, so this module
inspects the effective rules instead.  It is a rule check, not a live probe
from the backend machine.
"""

from __future__ import annotations

import ipaddress
import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from ipaddress import IPv4Network, IPv6Network, ip_address, ip_network
from pathlib import Path
from typing import Iterable
from urllib.parse import urlsplit

from .config import NotificationConfig

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_ANY = {"ANY", "*"}
_PROBE_TIMEOUT_SECONDS = 15
_Address = IPv4Network | IPv6Network


class FirewallProbeError(RuntimeError):
    """The host firewall rules could not be read."""


@dataclass(frozen=True)
class FirewallRule:
    name: str
    enabled: bool
    direction: str
    action: str
    protocol: str
    local_ports: tuple[str, ...]
    remote_addresses: tuple[str, ...]
    local_addresses: tuple[str, ...]
    profiles: tuple[str, ...]
    program: str = ""


@dataclass(frozen=True)
class FirewallSnapshot:
    rules: tuple[FirewallRule, ...]
    profiles: frozenset[str] = frozenset()
    default_inbound: str = "Block"


# Both scripts print one JSON object so Python does the rule evaluation.  The
# output is read-only: no firewall state is changed by the self-test.
_WSL_SCRIPT = r"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Stop'
$rules = @(Get-NetFirewallHyperVRule -PolicyStore ActiveStore | ForEach-Object {
  [pscustomobject]@{
    name = [string]$_.Name
    enabled = [bool]$_.Enabled
    direction = [string]$_.Direction
    action = [string]$_.Action
    protocol = [string]$_.Protocol
    local_ports = @($_.LocalPorts)
    remote_addresses = @($_.RemoteAddresses)
    local_addresses = @($_.LocalAddresses)
    profiles = @($_.Profiles)
    program = [string]$_.Program
  }
})
$profileRows = @(Get-NetFirewallHyperVProfile -PolicyStore ActiveStore -ErrorAction SilentlyContinue | Where-Object { $_.Enabled })
$profiles = @($profileRows | ForEach-Object { [string]$_.Profile })
$defaults = @($profileRows | ForEach-Object { [string]$_.DefaultInboundAction })
$defaultInbound = 'Block'
if ($defaults.Count -gt 0 -and @($defaults | Where-Object { $_ -eq 'Allow' }).Count -eq $defaults.Count) { $defaultInbound = 'Allow' }
[pscustomobject]@{ rules = $rules; profiles = $profiles; default_inbound = $defaultInbound } | ConvertTo-Json -Depth 6 -Compress
"""

_WINDOWS_SCRIPT_TEMPLATE = r"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Stop'
$targetPort = __PORT__
function Test-PortMatch($ports) {
  foreach ($item in @($ports)) {
    $text = ([string]$item).Trim()
    if ($text -eq '' -or $text -match '^(?i)any$' -or $text -eq '*') { return $true }
    if ($text -match '^\d+$' -and [int]$text -eq $targetPort) { return $true }
    if ($text -match '^(\d+)\s*-\s*(\d+)$' -and [int]$Matches[1] -le $targetPort -and $targetPort -le [int]$Matches[2]) { return $true }
  }
  return $false
}
$raw = @(Get-NetFirewallRule -PolicyStore ActiveStore -Direction Inbound -Enabled True)
$portFilters = @($raw | Get-NetFirewallPortFilter -ErrorAction SilentlyContinue)
$appFilters = @($raw | Get-NetFirewallApplicationFilter -ErrorAction SilentlyContinue)
$addrFilters = @($raw | Get-NetFirewallAddressFilter -ErrorAction SilentlyContinue)
$rules = @()
for ($i = 0; $i -lt $raw.Count; $i++) {
  $r = $raw[$i]
  $pf = if ($i -lt $portFilters.Count) { $portFilters[$i] } else { $null }
  $proto = if ($pf) { ([string]$pf.Protocol).ToUpperInvariant() } else { '' }
  if ($proto -notin @('', 'ANY', 'TCP', '6', '256')) { continue }
  $ports = if ($pf) { @($pf.LocalPort) } else { @() }
  if (-not (Test-PortMatch $ports)) { continue }
  $af = if ($i -lt $appFilters.Count) { $appFilters[$i] } else { $null }
  $df = if ($i -lt $addrFilters.Count) { $addrFilters[$i] } else { $null }
  $rules += [pscustomobject]@{
    name = [string]$r.DisplayName
    enabled = [bool]$r.Enabled
    direction = [string]$r.Direction
    action = [string]$r.Action
    protocol = $proto
    local_ports = $ports
    remote_addresses = if ($df) { @($df.RemoteAddress) } else { @() }
    local_addresses = if ($df) { @($df.LocalAddress) } else { @() }
    profiles = @([string]$r.Profile)
    program = if ($af) { [string]$af.Program } else { '' }
  }
}
$conn = @(Get-NetConnectionProfile -ErrorAction SilentlyContinue | ForEach-Object {
  $category = [string]$_.NetworkCategory
  if ($category -eq 'DomainAuthenticated') { 'Domain' } else { $category }
} | Select-Object -Unique)
$fwProfiles = @(Get-NetFirewallProfile -PolicyStore ActiveStore -ErrorAction SilentlyContinue)
if ($conn.Count -eq 0) { $conn = @($fwProfiles | ForEach-Object { [string]$_.Name }) }
$active = @($fwProfiles | Where-Object { $conn -contains [string]$_.Name })
$defaults = @($active | ForEach-Object { [string]$_.DefaultInboundAction })
$defaultInbound = 'Block'
if ($defaults.Count -gt 0 -and @($defaults | Where-Object { $_ -eq 'Allow' }).Count -eq $defaults.Count) { $defaultInbound = 'Allow' }
[pscustomobject]@{ rules = $rules; profiles = $conn; default_inbound = $defaultInbound } | ConvertTo-Json -Depth 6 -Compress
"""


def _is_loopback_host(host: str | None) -> bool:
    value = (host or "").strip()
    if value.lower() in _LOOPBACK_HOSTS:
        return True
    try:
        return ip_address(value).is_loopback
    except ValueError:
        return False


def _completion_host(config: NotificationConfig) -> str | None:
    if not config.completion_url:
        return None
    try:
        return urlsplit(config.completion_url).hostname
    except ValueError:
        return None


def _completion_port(config: NotificationConfig) -> int | None:
    if not config.completion_url:
        return None
    try:
        parts = urlsplit(config.completion_url)
        return parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None


def _text_list(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    items = value if isinstance(value, (list, tuple)) else [value]
    out: list[str] = []
    for item in items:
        if item is None:
            continue
        for part in str(item).split(","):
            text = part.strip()
            if text:
                out.append(text)
    return tuple(out)


def _truthy(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in ("true", "1", "yes")


def _snapshot(data: dict) -> FirewallSnapshot:
    raw_rules = data.get("rules") or []
    if isinstance(raw_rules, dict):
        raw_rules = [raw_rules]
    rules: list[FirewallRule] = []
    for raw in raw_rules:
        if not isinstance(raw, dict):
            continue
        rules.append(
            FirewallRule(
                name=str(raw.get("name") or ""),
                enabled=_truthy(raw.get("enabled")),
                direction=str(raw.get("direction") or ""),
                action=str(raw.get("action") or ""),
                protocol=str(raw.get("protocol") or ""),
                local_ports=_text_list(raw.get("local_ports")),
                remote_addresses=_text_list(raw.get("remote_addresses")),
                local_addresses=_text_list(raw.get("local_addresses")),
                profiles=_text_list(raw.get("profiles")),
                program=str(raw.get("program") or ""),
            )
        )
    profiles = frozenset(str(item).upper() for item in _text_list(data.get("profiles")))
    default_inbound = str(data.get("default_inbound") or "Block")
    return FirewallSnapshot(tuple(rules), profiles, default_inbound)


def detect_platform() -> str:
    """Return "windows", "wsl", or "other"."""
    if sys.platform == "win32":
        return "windows"
    try:
        version = Path("/proc/version").read_text(encoding="utf-8", errors="replace")
    except OSError:
        version = ""
    if "microsoft" in version.lower():
        return "wsl"
    return "other"


def _powershell() -> str | None:
    names = ("powershell.exe", "powershell", "pwsh.exe", "pwsh") if sys.platform == "win32" else ("powershell.exe",)
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    if sys.platform != "win32":
        for path in (
            "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
            "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/pwsh.exe",
        ):
            if Path(path).exists():
                return path
    return None


def _first_error_line(text: str) -> str:
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped:
            return stripped[:160]
    return "未知错误"


def _run_powershell(script: str) -> dict:
    exe = _powershell()
    if not exe:
        raise FirewallProbeError("未找到 PowerShell")
    try:
        completed = subprocess.run(
            [exe, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_PROBE_TIMEOUT_SECONDS,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise FirewallProbeError(f"读取规则超时（{_PROBE_TIMEOUT_SECONDS} 秒）") from exc
    except OSError as exc:
        raise FirewallProbeError(f"无法启动 PowerShell：{exc}") from exc
    if completed.returncode != 0:
        raise FirewallProbeError(_first_error_line(completed.stderr))
    try:
        data = json.loads(completed.stdout)
    except ValueError as exc:
        raise FirewallProbeError("规则输出不是有效的 JSON") from exc
    if not isinstance(data, dict):
        raise FirewallProbeError("规则输出格式无效")
    return data


def _probe_wsl() -> FirewallSnapshot:
    return _snapshot(_run_powershell(_WSL_SCRIPT))


def _probe_windows(port: int) -> FirewallSnapshot:
    script = _WINDOWS_SCRIPT_TEMPLATE.replace("__PORT__", str(int(port)))
    return _snapshot(_run_powershell(script))


def _probe(platform: str, port: int) -> FirewallSnapshot:
    if platform == "wsl":
        return _probe_wsl()
    if platform == "windows":
        return _probe_windows(port)
    raise FirewallProbeError(f"不支持的平台：{platform}")


def _port_matches(ports: Iterable[str], port: int) -> bool:
    for value in ports:
        item = value.strip().upper()
        if item in _ANY:
            return True
        if item.isdigit() and int(item) == port:
            return True
        if "-" in item:
            start, _, end = item.partition("-")
            start, end = start.strip(), end.strip()
            if start.isdigit() and end.isdigit() and int(start) <= port <= int(end):
                return True
    return False


def _protocol_matches(protocol: str) -> bool:
    return (protocol or "").strip().upper() in ("", "ANY", "TCP", "6", "256")


def _local_subnets(local_ip: str | None) -> tuple[_Address, ...]:
    if not local_ip:
        return ()
    try:
        addr = ip_address(local_ip)
    except ValueError:
        return ()
    prefix = 24 if addr.version == 4 else 64
    return (ip_network(f"{addr}/{prefix}", strict=False),)


def _rule_networks(values: Iterable[str], local_subnets: tuple[_Address, ...]) -> tuple[list[_Address], bool]:
    """Translate Windows address specs into networks; second item means Any."""
    texts = [value.strip() for value in values if value and value.strip()]
    if not texts:
        return [], True
    networks: list[_Address] = []
    for text in texts:
        upper = text.upper()
        if upper in _ANY:
            return [], True
        if upper == "LOCALSUBNET":
            networks.extend(local_subnets)
            continue
        if "-" in text and "/" not in text:
            start, _, end = text.partition("-")
            try:
                networks.extend(ipaddress.summarize_address_range(ip_address(start.strip()), ip_address(end.strip())))
            except ValueError:
                continue
            continue
        try:
            if "/" in text:
                networks.append(ip_network(text, strict=False))
            else:
                addr = ip_address(text)
                networks.append(ip_network(f"{addr}/{addr.max_prefixlen}", strict=False))
        except ValueError:
            # Named address sets such as Internet/DNS/RPC cannot be proven to
            # cover the backend address, so they are ignored.
            continue
    return networks, False


def _covers(rule_networks: list[_Address], target: _Address) -> bool:
    if not rule_networks:
        return False
    remaining: list[_Address] = [target]
    for rule_net in rule_networks:
        if not remaining:
            return True
        next_remaining: list[_Address] = []
        for item in remaining:
            if item.version != rule_net.version:
                next_remaining.append(item)
            elif item.subnet_of(rule_net):
                continue
            elif rule_net.subnet_of(item):
                next_remaining.extend(item.address_exclude(rule_net))
            else:
                next_remaining.append(item)
        remaining = next_remaining
    return not remaining


def _profile_ok(rule: FirewallRule, profiles: frozenset[str]) -> bool:
    if not profiles:
        return True
    raw = [item.strip().upper() for item in rule.profiles if item.strip()]
    if not raw or "ANY" in raw or "*" in raw:
        return True
    rule_profiles: set[str] = set()
    for item in raw:
        if item.isdigit():
            # Hyper-V firewall rules expose Profile as a bit mask: 0 = Any,
            # 1 = Domain, 2 = Private, 4 = Public.
            bits = int(item)
            if bits == 0:
                return True
            if bits & 1:
                rule_profiles.add("DOMAIN")
            if bits & 2:
                rule_profiles.add("PRIVATE")
            if bits & 4:
                rule_profiles.add("PUBLIC")
        elif item in ("DOMAINAUTHENTICATED",):
            rule_profiles.add("DOMAIN")
        else:
            rule_profiles.add(item)
    return bool(rule_profiles & profiles)


def _is_system_default_rule(rule: FirewallRule) -> bool:
    """MPSSVC_* rules mirror Windows' built-in default policy.

    The default inbound action is already reported separately as
    ``FirewallSnapshot.default_inbound``; treating these rows as explicit
    block/allow rules would override a user-created allow rule.
    """
    return rule.name.strip().upper().startswith("MPSSVC_")


def _rule_applies(
    rule: FirewallRule,
    port: int,
    profiles: frozenset[str],
    local_ip: str | None,
    local_subnets: tuple[_Address, ...],
) -> bool:
    if not rule.enabled:
        return False
    if rule.direction.strip().upper() not in ("", "INBOUND"):
        return False
    if not _protocol_matches(rule.protocol):
        return False
    if not _port_matches(rule.local_ports, port):
        return False
    program = rule.program.strip()
    if program and program.upper() not in _ANY:
        return False
    if not _profile_ok(rule, profiles):
        return False
    if local_ip:
        local_nets, any_local = _rule_networks(rule.local_addresses, local_subnets)
        if not any_local:
            try:
                addr = ip_address(local_ip)
            except ValueError:
                return False
            if not any(net.version == addr.version and addr in net for net in local_nets):
                return False
    return True


def _rule_names(rules: Iterable[FirewallRule], limit: int = 2) -> str:
    names: list[str] = []
    for rule in rules:
        name = rule.name.strip() or "未命名规则"
        if name not in names:
            names.append(name)
    if len(names) > limit:
        return "、".join(names[:limit]) + f" 等 {len(names)} 条"
    return "、".join(names)


def _scope_text(rules: Iterable[FirewallRule]) -> str:
    scopes: list[str] = []
    for rule in rules:
        for scope in rule.remote_addresses or ("Any",):
            if scope not in scopes:
                scopes.append(scope)
    return "、".join(scopes) if scopes else "Any"


def evaluate_rules(
    rules: Iterable[FirewallRule],
    *,
    port: int,
    sources: tuple[_Address, ...],
    profiles: frozenset[str] = frozenset(),
    local_ip: str | None = None,
    default_inbound: str = "Block",
) -> tuple[str, str]:
    """Return (status, detail) for inbound TCP ``port`` from ``sources``."""
    rule_list = [rule for rule in rules if not _is_system_default_rule(rule)]
    local_subnets = _local_subnets(local_ip)
    applicable = [
        rule for rule in rule_list
        if _rule_applies(rule, port, profiles, local_ip, local_subnets)
    ]
    default_allow = default_inbound.strip().upper() == "ALLOW"

    uncovered: list[_Address] = []
    blocked: list[tuple[_Address, FirewallRule]] = []
    allowed_by: dict[_Address, FirewallRule] = {}
    default_allowed: list[_Address] = []
    for source in sources:
        allow_rule: FirewallRule | None = None
        block_rule: FirewallRule | None = None
        for rule in applicable:
            nets, any_addr = _rule_networks(rule.remote_addresses, local_subnets)
            if not any_addr and not _covers(nets, source):
                continue
            action = rule.action.strip().upper()
            if action == "ALLOW":
                if allow_rule is None:
                    allow_rule = rule
            elif action in ("BLOCK", "DENY"):
                block_rule = rule
        if block_rule is not None:
            blocked.append((source, block_rule))
        elif allow_rule is not None:
            allowed_by[source] = allow_rule
        elif default_allow:
            default_allowed.append(source)
        else:
            uncovered.append(source)

    if blocked:
        source, rule = blocked[0]
        names = _rule_names([rule for _, rule in blocked])
        return "fail", f"防火墙阻止规则（{names}）拦截了来自 {source} 的 TCP {port} 入站访问；请调整阻止规则。"

    if uncovered:
        uncovered_text = "、".join(str(item) for item in uncovered)
        transport = [
            rule for rule in rule_list
            if rule.direction.strip().upper() in ("", "INBOUND")
            and _protocol_matches(rule.protocol)
            and _port_matches(rule.local_ports, port)
            and (not rule.program.strip() or rule.program.strip().upper() in _ANY)
            and rule.action.strip().upper() == "ALLOW"
        ]
        scoped = [
            rule for rule in transport
            if _rule_applies(rule, port, profiles, local_ip, local_subnets)
        ]
        if scoped:
            return (
                "fail",
                f"防火墙虽有 TCP {port} 入站放行规则，但来源范围（{_scope_text(scoped)}）"
                f"未覆盖后端 {uncovered_text}；请把放行规则的来源改为包含 {uncovered_text}（或对应网段）。",
            )
        enabled_transport = [rule for rule in transport if rule.enabled]
        if enabled_transport:
            if not any(_profile_ok(rule, profiles) for rule in enabled_transport):
                active = "、".join(sorted(profiles)) if profiles else "当前配置文件"
                return (
                    "fail",
                    f"TCP {port} 的放行规则（{_rule_names(enabled_transport)}）不适用于当前防火墙配置文件"
                    f"（{active}）；请检查规则的配置文件设置。",
                )
            return (
                "fail",
                f"TCP {port} 的放行规则（{_rule_names(enabled_transport)}）只对本机特定地址生效，"
                f"未覆盖后端访问的地址；请检查规则的本地地址限制。",
            )
        if transport:
            return (
                "fail",
                f"TCP {port} 的入站放行规则（{_rule_names(transport)}）未启用；请启用后重试。",
            )
        return (
            "fail",
            f"未找到放行 TCP {port} 入站的本机防火墙规则；后端 {uncovered_text} 无法访问前端监听端口。",
        )

    source_text = "、".join(str(item) for item in sources)
    allow_names = _rule_names(allowed_by.values())
    if allowed_by and default_allowed:
        detail = (
            f"本机防火墙已放行 TCP {port} 入站，来源覆盖 {source_text}"
            f"（规则：{allow_names}；其余来源由默认允许策略放行）。"
        )
    elif allowed_by:
        detail = f"本机防火墙已放行 TCP {port} 入站，来源覆盖 {source_text}（规则：{allow_names}）。"
    else:
        detail = f"本机防火墙默认允许入站，未发现阻止 {source_text} 访问 TCP {port} 的规则。"
    return "ok", detail


def check_inbound(config: NotificationConfig, *, platform: str | None = None) -> tuple[str, str]:
    """Check that host firewall rules allow the backend to reach the listener."""
    host = (config.listen_host or "").strip()
    port = config.listen_port
    completion_host = _completion_host(config)
    if _is_loopback_host(host):
        if (completion_host and not _is_loopback_host(completion_host)) or config.allowed_cidrs:
            target = config.completion_url or f"{host}:{port}"
            return (
                "fail",
                f"前端只监听回环地址 {host}，局域网后端无法访问 {target}；"
                "请把 listen_host 改为 0.0.0.0 或局域网地址。",
            )
        return "ok", f"仅监听本机回环地址 {host}，无需防火墙入站放行。"

    bad: list[str] = []
    sources: list[_Address] = []
    for item in config.allowed_cidrs:
        try:
            sources.append(ip_network(item, strict=False))
        except ValueError:
            bad.append(item)
    if bad:
        return "fail", f"allowed_cidrs 含非法网段：{'、'.join(bad)}，无法验证防火墙来源范围。"
    if not sources:
        return "fail", f"监听 {host}:{port} 但未配置 allowed_cidrs，无法确定需要放行的后端来源。"

    source_text = "、".join(str(item) for item in sources)
    resolved = platform or detect_platform()
    if resolved not in ("wsl", "windows"):
        return (
            "skip",
            f"当前平台（{resolved}）暂不支持自动检查防火墙；请手动确认已放行 TCP {port} 入站，"
            f"来源 {source_text}。",
        )
    try:
        snapshot = _probe(resolved, port)
    except FirewallProbeError as exc:
        return (
            "skip",
            f"无法读取本机防火墙规则：{exc}；请手动确认已放行 TCP {port} 入站，来源 {source_text}。",
        )
    local_ip = None
    if completion_host:
        try:
            local_ip = str(ip_address(completion_host))
        except ValueError:
            local_ip = None
    if local_ip is None and host not in ("0.0.0.0", "::"):
        try:
            local_ip = str(ip_address(host))
        except ValueError:
            local_ip = None
    return evaluate_rules(
        snapshot.rules,
        port=port,
        sources=tuple(sources),
        profiles=snapshot.profiles,
        local_ip=local_ip,
        default_inbound=snapshot.default_inbound,
    )
