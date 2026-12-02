"""IP/CIDR and country allowlist/blocklist access control for remote deployments."""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

COUNTRY_RE = re.compile(r"^(?:[A-Z]{2}|T1)$")
HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]+$")
DEFAULT_IP_HEADER = "CF-Connecting-IP"
DEFAULT_COUNTRY_HEADER = "CF-IPCountry"
MAX_POLICY_ENTRIES = 256


def parse_networks(raw: str | list[str] | tuple[str, ...] | None) -> tuple[IPNetwork, ...]:
    if raw is None:
        return ()
    tokens = raw.split(",") if isinstance(raw, str) else list(raw)
    networks: list[IPNetwork] = []
    seen: set[str] = set()
    for token in tokens:
        if not isinstance(token, str):
            raise ValueError("IP/CIDR entries must be strings")
        cleaned = token.strip()
        if not cleaned:
            continue
        try:
            network = ipaddress.ip_network(cleaned, strict=False)
        except ValueError as exc:
            raise ValueError(f"invalid IP or CIDR: {cleaned}") from exc
        canonical = str(network)
        if canonical not in seen:
            seen.add(canonical)
            networks.append(network)
    if len(networks) > MAX_POLICY_ENTRIES:
        raise ValueError(f"at most {MAX_POLICY_ENTRIES} IP/CIDR entries are allowed")
    return tuple(networks)


def parse_countries(raw: str | list[str] | tuple[str, ...] | None) -> frozenset[str]:
    if raw is None:
        return frozenset()
    tokens = raw.split(",") if isinstance(raw, str) else list(raw)
    codes: set[str] = set()
    for token in tokens:
        if not isinstance(token, str):
            raise ValueError("country codes must be strings")
        cleaned = token.strip().upper()
        if not cleaned:
            continue
        if not COUNTRY_RE.fullmatch(cleaned):
            raise ValueError(f"invalid ISO country code: {cleaned}")
        codes.add(cleaned)
    if len(codes) > MAX_POLICY_ENTRIES:
        raise ValueError(f"at most {MAX_POLICY_ENTRIES} country codes are allowed")
    return frozenset(codes)


def validate_header_name(name: str, default: str) -> str:
    cleaned = name.strip()
    if not cleaned:
        return default
    if not HEADER_NAME_RE.fullmatch(cleaned):
        raise ValueError(f"invalid HTTP header name: {cleaned}")
    return cleaned


def _header_get(headers: Mapping[str, str], target: str) -> str:
    lowered = target.lower()
    for key, value in headers.items():
        if key.lower() == lowered:
            return value.strip()
    return ""


def _parse_ip(raw: str) -> IPAddress | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.startswith("[") and "]" in cleaned:
        cleaned = cleaned[1 : cleaned.index("]")]
    elif cleaned.count(":") == 1 and "." in cleaned:
        cleaned = cleaned.split(":", 1)[0]
    try:
        return ipaddress.ip_address(cleaned)
    except ValueError:
        return None


def _in_networks(address: IPAddress | None, networks: tuple[IPNetwork, ...]) -> bool:
    return address is not None and any(address in network for network in networks)


@dataclass(frozen=True)
class AccessDecision:
    allowed: bool
    reason: str
    client_ip: str
    country: str


@dataclass(frozen=True)
class AccessPolicy:
    allow_ips: tuple[IPNetwork, ...] = ()
    deny_ips: tuple[IPNetwork, ...] = ()
    allow_countries: frozenset[str] = frozenset()
    deny_countries: frozenset[str] = frozenset()
    trusted_proxies: tuple[IPNetwork, ...] = ()
    ip_header: str = DEFAULT_IP_HEADER
    country_header: str = DEFAULT_COUNTRY_HEADER

    @property
    def is_active(self) -> bool:
        return bool(
            self.allow_ips or self.deny_ips or self.allow_countries or self.deny_countries
        )

    @classmethod
    def from_environment(cls) -> AccessPolicy:
        return cls(
            allow_ips=parse_networks(os.getenv("ACCESS_ALLOW_IPS", "")),
            deny_ips=parse_networks(os.getenv("ACCESS_DENY_IPS", "")),
            allow_countries=parse_countries(os.getenv("ACCESS_ALLOW_COUNTRIES", "")),
            deny_countries=parse_countries(os.getenv("ACCESS_DENY_COUNTRIES", "")),
            trusted_proxies=parse_networks(os.getenv("ACCESS_TRUSTED_PROXIES", "")),
            ip_header=validate_header_name(
                os.getenv("ACCESS_IP_HEADER", DEFAULT_IP_HEADER), DEFAULT_IP_HEADER
            ),
            country_header=validate_header_name(
                os.getenv("ACCESS_COUNTRY_HEADER", DEFAULT_COUNTRY_HEADER),
                DEFAULT_COUNTRY_HEADER,
            ),
        )

    def with_overrides(self, overrides: Mapping[str, Any]) -> AccessPolicy:
        if not overrides:
            return self
        return AccessPolicy(
            allow_ips=(
                parse_networks(overrides["allow_ips"])
                if "allow_ips" in overrides
                else self.allow_ips
            ),
            deny_ips=(
                parse_networks(overrides["deny_ips"])
                if "deny_ips" in overrides
                else self.deny_ips
            ),
            allow_countries=(
                parse_countries(overrides["allow_countries"])
                if "allow_countries" in overrides
                else self.allow_countries
            ),
            deny_countries=(
                parse_countries(overrides["deny_countries"])
                if "deny_countries" in overrides
                else self.deny_countries
            ),
            trusted_proxies=self.trusted_proxies,
            ip_header=self.ip_header,
            country_header=self.country_header,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "active": self.is_active,
            "allow_ips": [str(network) for network in self.allow_ips],
            "deny_ips": [str(network) for network in self.deny_ips],
            "allow_countries": sorted(self.allow_countries),
            "deny_countries": sorted(self.deny_countries),
            "trusted_proxies": [str(network) for network in self.trusted_proxies],
            "ip_header": self.ip_header,
            "country_header": self.country_header,
        }

    def resolve_client(
        self, peer_ip: str, headers: Mapping[str, str]
    ) -> tuple[IPAddress | None, str]:
        peer = _parse_ip(peer_ip)
        if not _in_networks(peer, self.trusted_proxies):
            return peer, ""

        client = peer
        forwarded = _header_get(headers, self.ip_header)
        if not forwarded and self.ip_header.lower() != "x-forwarded-for":
            forwarded = _header_get(headers, "X-Forwarded-For")
        if forwarded:
            hops = [part.strip() for part in forwarded.split(",") if part.strip()]
            # Walk right-to-left skipping trusted proxies so clients cannot spoof left-hand hops.
            resolved: IPAddress | None = None
            for hop in reversed(hops):
                candidate = _parse_ip(hop)
                if candidate is None:
                    break
                resolved = candidate
                if not _in_networks(candidate, self.trusted_proxies):
                    break
            if resolved is not None:
                client = resolved

        raw_country = _header_get(headers, self.country_header).upper()
        if not raw_country and self.country_header.lower() != "x-country-code":
            raw_country = _header_get(headers, "X-Country-Code").upper()
        country = raw_country if COUNTRY_RE.fullmatch(raw_country) and raw_country != "XX" else ""
        return client, country

    def evaluate(self, peer_ip: str, headers: Mapping[str, str]) -> AccessDecision:
        client, country = self.resolve_client(peer_ip, headers)
        client_str = str(client) if client is not None else ""
        if not self.is_active:
            return AccessDecision(True, "policy_disabled", client_str, country)
        if _in_networks(client, self.deny_ips):
            return AccessDecision(False, "ip_denied", client_str, country)
        if country and country in self.deny_countries:
            return AccessDecision(False, "country_denied", client_str, country)
        if self.allow_ips or self.allow_countries:
            ip_ok = bool(self.allow_ips) and _in_networks(client, self.allow_ips)
            country_ok = bool(self.allow_countries) and bool(country) and (
                country in self.allow_countries
            )
            if ip_ok:
                return AccessDecision(True, "ip_allowed", client_str, country)
            if country_ok:
                return AccessDecision(True, "country_allowed", client_str, country)
            return AccessDecision(False, "not_allowlisted", client_str, country)
        return AccessDecision(True, "allowed", client_str, country)


def render_nginx_access_conf(policy: AccessPolicy) -> str:
    """Render an optional Nginx http-context snippet enforcing this policy natively."""
    lines = [
        "# Generated by `framefeed --render-nginx-access`.",
        "# Include inside the Nginx `http { ... }` block, then add:",
        "#   if ($ff_access_allowed = 0) { return 404; }",
        "# inside your FrameFeed `server { ... }` block.",
        "",
    ]
    if not policy.is_active:
        lines.append("map $remote_addr $ff_access_allowed { default 1; }")
        return "\n".join(lines) + "\n"

    country_var = "$http_" + policy.country_header.lower().replace("-", "_")
    if policy.trusted_proxies:
        lines.append("# Trust client IP/country headers only from configured proxies.")
        for proxy in policy.trusted_proxies:
            lines.append(f"set_real_ip_from {proxy};")
        lines.append(f"real_ip_header {policy.ip_header};")
        lines.append("real_ip_recursive on;")
        lines.append("")
        lines.append("geo $realip_remote_addr $ff_proxy_trusted {")
        lines.append("    default 0;")
        for proxy in policy.trusted_proxies:
            lines.append(f"    {proxy} 1;")
        lines.append("}")
    else:
        lines.append("map $remote_addr $ff_proxy_trusted { default 0; }")
    lines.append("")

    lines.append("geo $ff_ip_denied {")
    lines.append("    default 0;")
    for network in policy.deny_ips:
        lines.append(f"    {network} 1;")
    lines.append("}")
    lines.append("")

    lines.append("geo $ff_ip_allowed {")
    lines.append("    default 0;")
    for network in policy.allow_ips:
        lines.append(f"    {network} 1;")
    lines.append("}")
    lines.append("")

    lines.append(f'map "$ff_proxy_trusted:{country_var}" $ff_country_denied {{')
    lines.append("    default 0;")
    for code in sorted(policy.deny_countries):
        lines.append(f"    ~*^1:{code}$ 1;")
    lines.append("}")
    lines.append("")

    lines.append(f'map "$ff_proxy_trusted:{country_var}" $ff_country_allowed {{')
    lines.append("    default 0;")
    for code in sorted(policy.allow_countries):
        lines.append(f"    ~*^1:{code}$ 1;")
    lines.append("}")
    lines.append("")

    has_allowlist = bool(policy.allow_ips or policy.allow_countries)
    lines.append(
        'map "$ff_ip_denied:$ff_country_denied:$ff_ip_allowed:$ff_country_allowed" '
        "$ff_access_allowed {"
    )
    if has_allowlist:
        lines.append("    default 0;")
        lines.append('    "0:0:1:0" 1;')
        lines.append('    "0:0:0:1" 1;')
        lines.append('    "0:0:1:1" 1;')
    else:
        lines.append("    default 1;")
        lines.append('    "~^1:" 0;')
        lines.append('    "~^0:1:" 0;')
    lines.append("}")
    return "\n".join(lines) + "\n"
