import json
import threading
import urllib.error
import urllib.request
from dataclasses import replace
from http.server import ThreadingHTTPServer

import pytest
from PIL import Image

from framefeed.access import (
    AccessPolicy,
    parse_countries,
    parse_networks,
    render_nginx_access_conf,
)
from framefeed.admin_server import build_handler
from framefeed.app import Config, Worker, main


def test_parse_validation():
    assert [str(n) for n in parse_networks("10.0.0.0/24, 198.51.100.42")] == [
        "10.0.0.0/24",
        "198.51.100.42/32",
    ]
    assert parse_countries("us, ca, T1") == frozenset({"US", "CA", "T1"})
    with pytest.raises(ValueError):
        parse_networks("not-an-ip")
    with pytest.raises(ValueError):
        parse_countries("USA")


def test_deny_overrides_allow_and_lan_bypass_with_country_allowlist():
    policy = AccessPolicy(
        allow_ips=parse_networks("10.0.0.0/24"),
        deny_ips=parse_networks("198.51.100.99/32"),
        allow_countries=parse_countries("US,CA"),
        deny_countries=parse_countries("RU"),
        trusted_proxies=parse_networks("172.16.0.0/12"),
    )

    # Direct LAN peer works without any country header.
    lan = policy.evaluate("10.0.0.42", {})
    assert lan.allowed and lan.reason == "ip_allowed"

    # Remote visitor via trusted proxy from US is allowed.
    us = policy.evaluate("172.18.0.2", {"CF-Connecting-IP": "198.51.100.10", "CF-IPCountry": "US"})
    assert us.allowed and us.reason == "country_allowed" and us.client_ip == "198.51.100.10"

    # Explicitly denied IP is blocked even from an allowed country.
    denied_ip = policy.evaluate(
        "172.18.0.2", {"CF-Connecting-IP": "198.51.100.99", "CF-IPCountry": "US"}
    )
    assert not denied_ip.allowed and denied_ip.reason == "ip_denied"

    # Non-allowlisted country or missing country from remote peer is blocked.
    de = policy.evaluate("172.18.0.2", {"CF-Connecting-IP": "198.51.100.10", "CF-IPCountry": "DE"})
    assert not de.allowed and de.reason == "not_allowlisted"
    missing = policy.evaluate("172.18.0.2", {"CF-Connecting-IP": "198.51.100.10"})
    assert not missing.allowed and missing.reason == "not_allowlisted"


def test_untrusted_peer_cannot_spoof_forwarded_ip_or_country():
    policy = AccessPolicy(
        allow_ips=parse_networks("10.0.0.0/24"),
        allow_countries=parse_countries("US"),
        trusted_proxies=parse_networks("172.16.0.0/12"),
    )
    spoofed = policy.evaluate(
        "203.0.113.55",
        {"CF-Connecting-IP": "10.0.0.5", "X-Forwarded-For": "10.0.0.5", "CF-IPCountry": "US"},
    )
    assert not spoofed.allowed
    assert spoofed.client_ip == "203.0.113.55"
    assert spoofed.country == ""

    # Rightmost untrusted hop wins in X-Forwarded-For so left-hand spoofing fails.
    xff_policy = AccessPolicy(
        allow_ips=parse_networks("10.0.0.0/24"),
        trusted_proxies=parse_networks("172.16.0.0/12"),
        ip_header="X-Forwarded-For",
    )
    xff_spoof = xff_policy.evaluate(
        "172.18.0.5",
        {"X-Forwarded-For": "10.0.0.5, 203.0.113.77, 172.18.0.2"},
    )
    assert not xff_spoof.allowed
    assert xff_spoof.client_ip == "203.0.113.77"


def test_country_denylist_only_blocks_listed_countries():
    policy = AccessPolicy(
        deny_countries=parse_countries("RU,KP"),
        trusted_proxies=parse_networks("127.0.0.1/32"),
    )
    assert not policy.evaluate("127.0.0.1", {"CF-IPCountry": "RU"}).allowed
    assert policy.evaluate("127.0.0.1", {"CF-IPCountry": "US"}).allowed
    assert policy.evaluate("127.0.0.1", {}).allowed


def test_render_nginx_access_conf_and_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STATE_DIR", str(tmp_path))
    monkeypatch.setenv("ACCESS_ALLOW_IPS", "10.0.0.0/24")
    monkeypatch.setenv("ACCESS_DENY_IPS", "203.0.113.0/24")
    monkeypatch.setenv("ACCESS_ALLOW_COUNTRIES", "US,CA")
    monkeypatch.setenv("ACCESS_TRUSTED_PROXIES", "172.16.0.0/12")

    conf = render_nginx_access_conf(AccessPolicy.from_environment())
    assert "set_real_ip_from 172.16.0.0/12;" in conf
    assert "geo $realip_remote_addr $ff_proxy_trusted" in conf
    assert "10.0.0.0/24 1;" in conf
    assert "203.0.113.0/24 1;" in conf
    assert "~*^1:US$ 1;" in conf
    assert "$ff_access_allowed" in conf

    assert main(["--render-nginx-access"]) == 0
    assert "$ff_access_allowed" in capsys.readouterr().out


def test_admin_server_enforces_access_policy_and_prevents_lockout(tmp_path, monkeypatch):
    photos = tmp_path / "photos"
    photos.mkdir()
    Image.new("RGB", (160, 120), "navy").save(photos / "sample.jpg")
    secret = tmp_path / "secret"
    secret.write_text("a" * 64, encoding="utf-8")
    token_file = tmp_path / "api_token"
    token_file.write_text("test-bearer-token-12345", encoding="utf-8")

    monkeypatch.setenv("ADMIN_API_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("ACCESS_ALLOW_IPS", "127.0.0.1/32")
    monkeypatch.setenv("ACCESS_ALLOW_COUNTRIES", "US")
    monkeypatch.setenv("ACCESS_TRUSTED_PROXIES", "127.0.0.1/32")

    cfg = replace(
        Config.from_environment(),
        photo_dir=photos,
        site_root=tmp_path / "site",
        state_dir=tmp_path / "state",
        frame_secret_file=secret,
        album_url_file=tmp_path / "unused",
        face_detector="none",
        analysis_batch_size=0,
    )
    worker = Worker(cfg)
    server = ThreadingHTTPServer(("127.0.0.1", 0), build_handler(worker))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        auth = {"Authorization": "Bearer test-bearer-token-12345"}

        # auth_request check endpoint: 204 for US, 403 for DE.
        req_ok = urllib.request.Request(
            f"{base}/admin/api/access-check",
            headers={"CF-Connecting-IP": "198.51.100.1", "CF-IPCountry": "US"},
        )
        with urllib.request.urlopen(req_ok) as resp:
            assert resp.status == 204

        req_blocked = urllib.request.Request(
            f"{base}/admin/api/access-check",
            headers={"CF-Connecting-IP": "198.51.100.1", "CF-IPCountry": "DE"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req_blocked)
        assert exc.value.code == 403

        # Blocked remote visitor gets stealth 404 on /admin/ instead of login page.
        req_admin_blocked = urllib.request.Request(
            f"{base}/admin/",
            headers={"CF-Connecting-IP": "198.51.100.1", "CF-IPCountry": "DE"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req_admin_blocked)
        assert exc.value.code == 404

        # Self-lockout guard rejects a PUT that would block the caller's own IP.
        lockout_req = urllib.request.Request(
            f"{base}/admin/api/access",
            data=json.dumps({"allow_ips": "198.51.100.5/32", "allow_countries": ""}).encode(),
            headers={**auth, "Content-Type": "application/json"},
            method="PUT",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(lockout_req)
        assert exc.value.code == 400

        # Valid update persists and takes effect immediately.
        update_req = urllib.request.Request(
            f"{base}/admin/api/access",
            data=json.dumps(
                {"allow_ips": "127.0.0.1/32", "allow_countries": "US,CA", "deny_countries": "RU"}
            ).encode(),
            headers={**auth, "Content-Type": "application/json"},
            method="PUT",
        )
        with urllib.request.urlopen(update_req) as resp:
            payload = json.loads(resp.read())
            assert payload["ok"] is True
            assert payload["access"]["allow_countries"] == ["CA", "US"]
            assert payload["access"]["deny_countries"] == ["RU"]
    finally:
        server.shutdown()
        server.server_close()
