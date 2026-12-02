"""Lightweight admin HTTP server for FrameFeed.

Provides a JSON API for status, configuration, and operations, plus a
self-contained single-page admin panel.  No external dependencies beyond
the Python standard library.
"""

from __future__ import annotations

import hashlib
import http.cookies
import ipaddress
import json
import logging
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from framefeed.app import (
    CONFIG_SCHEMA,
    PUBLISHED_FRAME_RE,
    Config,
    Worker,
    config_public,
    load_json,
    read_optional_secret,
)

from .frameops import display_health
from .frameops_admin import crop_targets, display_checkin, save_crop, serve_crop_image

LOG = logging.getLogger("framefeed.admin")

_SESSION_TTL = 86400
_sessions: dict[str, float] = {}
_sessions_lock = threading.Lock()

def _read_admin_password(config: Config) -> str | None:
    env_pw = os.getenv("ADMIN_PASSWORD", "").strip()
    if env_pw:
        return env_pw
    return read_optional_secret(config.admin_password_file)


def _read_api_token() -> str | None:
    return read_optional_secret(
        Path(os.getenv("ADMIN_API_TOKEN_FILE", "/run/secrets/admin_api_token"))
    )


def _secure_cookie() -> bool:
    return os.getenv("ADMIN_SECURE_COOKIE", "").lower() in {"1", "true", "yes"}


def _check_password(stored: str, candidate: str) -> bool:
    return secrets.compare_digest(
        hashlib.sha256(stored.encode()).hexdigest(),
        hashlib.sha256(candidate.encode()).hexdigest(),
    )


def _create_session() -> str:
    sid = secrets.token_hex(32)
    with _sessions_lock:
        _sessions[sid] = time.time() + _SESSION_TTL
    return sid


def _validate_session(sid: str) -> bool:
    with _sessions_lock:
        expires = _sessions.get(sid)
    if expires is None:
        return False
    if time.time() > expires:
        with _sessions_lock:
            _sessions.pop(sid, None)
        return False
    return True


def _destroy_session(sid: str) -> None:
    with _sessions_lock:
        _sessions.pop(sid, None)


def _purge_expired() -> None:
    now = time.time()
    with _sessions_lock:
        expired = [k for k, v in _sessions.items() if now > v]
        for k in expired:
            del _sessions[k]


class _AdminHandler(BaseHTTPRequestHandler):
    worker: Worker
    server_version = "FrameFeed-Admin/0.1"

    def log_message(self, format: str, *args: Any) -> None:
        LOG.debug(format, *args)

    def _peer_ip(self) -> str:
        return self.client_address[0] if self.client_address else ""

    def _lan_bypass(self) -> bool:
        config = self.worker.config
        host = self.headers.get("Host", "").lower()
        if not config.admin_lan_bypass or not host or host != config.admin_lan_host:
            return False
        try:
            # A proxy's forwarded addresses must never qualify for direct LAN access.
            peer = ipaddress.ip_address(self._peer_ip())
            return peer in ipaddress.ip_network(config.admin_lan_cidr)
        except ValueError:
            return False

    def _get_session_id(self) -> str | None:
        cookie_header = self.headers.get("Cookie", "")
        cookies = http.cookies.SimpleCookie()
        try:
            cookies.load(cookie_header)
        except http.cookies.CookieError:
            return None
        morsel = cookies.get("ff_session")
        return morsel.value if morsel else None

    def _is_authenticated(self) -> bool:
        authorization = self.headers.get("Authorization")
        if authorization is not None:
            scheme, _, candidate = authorization.partition(" ")
            token = _read_api_token()
            return bool(token and scheme.lower() == "bearer" and _check_password(token, candidate))
        config = self.worker.config
        if self._lan_bypass():
            return True
        sid = self._get_session_id()
        return bool(sid and _read_admin_password(config) and _validate_session(sid))

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        scheme = "https" if _secure_cookie() and not self._lan_bypass() else "http"
        return origin is None or origin == f"{scheme}://{self.headers.get('Host', '')}"

    def _send_private_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex, nofollow, noarchive, nosnippet, noimageindex")

    def _send_json(self, data: Any, status: int = 200, cookie: str | None = None) -> None:
        body = json.dumps(data, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self._send_private_headers()
        if cookie is not None:
            secure = "; Secure" if _secure_cookie() else ""
            header = f"{cookie}; HttpOnly; SameSite=Strict; Path=/admin{secure}"
            self.send_header("Set-Cookie", header)
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str, status: int = 200) -> None:
        body = html.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_private_headers()
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
            "form-action 'self'; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, message: str, status: int = 400) -> None:
        self._send_json({"error": message}, status)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 <= length <= 16_384:
            raise ValueError("request body must be at most 16 KiB")
        return self.rfile.read(length) if length else b""

    def _read_json_body(self) -> dict[str, Any]:
        raw = self._read_body()
        if not raw:
            return {}
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("expected JSON object")
        return value

    def _headers_dict(self) -> dict[str, str]:
        return {key: value for key, value in self.headers.items()}

    def _access_allowed(self) -> bool:
        policy = self.worker.access_policy()
        return policy.evaluate(self._peer_ip(), self._headers_dict()).allowed

    def _is_trusted_internal_checker(self) -> bool:
        try:
            peer = ipaddress.ip_address(self._peer_ip())
        except ValueError:
            return False
        if peer.is_loopback:
            return True
        policy = self.worker.access_policy()
        return any(peer in network for network in policy.trusted_proxies)

    def _handle_access_check(self) -> None:
        if not self._is_trusted_internal_checker():
            self._send_error_json("not found", 404)
            return
        decision = self.worker.access_policy().evaluate(self._peer_ip(), self._headers_dict())
        self.send_response(204 if decision.allowed else 403)
        self.send_header("Content-Length", "0")
        self._send_private_headers()
        self.end_headers()

    def do_GET(self) -> None:
        path = self.path.split("?")[0]
        if path == "/admin/api/access-check":
            self._handle_access_check()
            return
        if not self._access_allowed():
            self._send_error_json("not found", 404)
            return
        if path == "/admin/" or path == "/admin":
            self._send_html(_SPA_HTML)
            return
        if path.startswith("/admin/api/"):
            if not self._is_authenticated():
                if path == "/admin/api/status":
                    self._send_json({"authenticated": False}, 401)
                    return
                self._send_error_json("unauthorized", 401)
                return
            self._handle_api_get(path)
            return
        self.send_error(404)

    def do_POST(self) -> None:
        self._handle_write()

    def do_PATCH(self) -> None:
        self._handle_write()

    def do_PUT(self) -> None:
        self._handle_write()

    def _handle_write(self) -> None:
        path = self.path.split("?")[0]
        if not self._access_allowed():
            self._send_error_json("not found", 404)
            return
        if not self._same_origin():
            self._send_error_json("origin is not allowed", 403)
            return
        if self._lan_bypass() and self.headers.get_content_type() != "application/json":
            self._send_error_json("expected application/json", 415)
            return
        if self.command == "POST" and path == "/admin/api/display-checkin":
            display_checkin(self)
            return
        if self.command == "POST" and path == "/admin/api/login":
            self._handle_login()
            return
        if self.command == "POST" and path == "/admin/api/logout":
            self._handle_logout()
            return
        if path.startswith("/admin/api/"):
            if not self._is_authenticated():
                self._send_error_json("unauthorized", 401)
                return
            self._handle_api_write(path)
            return
        self.send_error(404)

    def _handle_login(self) -> None:
        config = self.worker.config
        if self._lan_bypass():
            self._send_json({"ok": True, "lan_bypass": True})
            return
        password = _read_admin_password(config)
        if not password:
            self._send_error_json("admin password not configured", 503)
            return
        if self.headers.get_content_type() != "application/json":
            self._send_error_json("expected application/json", 415)
            return
        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError):
            self._send_error_json("invalid JSON", 400)
            return
        candidate = body.get("password")
        if not isinstance(candidate, str) or not _check_password(password, candidate):
            self._send_error_json("incorrect password", 403)
            return
        _purge_expired()
        cookie = f"ff_session={_create_session()}; Max-Age={_SESSION_TTL}"
        self._send_json({"ok": True}, cookie=cookie)

    def _handle_logout(self) -> None:
        sid = self._get_session_id()
        if sid:
            _destroy_session(sid)
        self._send_json({"ok": True}, cookie="ff_session=; Max-Age=0")

    def _handle_api_get(self, path: str) -> None:
        worker = self.worker
        config = worker.config
        if path == "/admin/api/status":
            health = load_json(worker.health_path, {})
            state = load_json(worker.state_path, {})
            self._send_json({
                "authenticated": True,
                "health": health,
                "state": {
                    "photo_count": state.get("photo_count", 0),
                    "published_mode": state.get("published_mode", ""),
                    "published_frame": state.get("published_frame", ""),
                    "published_at": state.get("published_at", 0),
                    "published_layout": state.get("published_layout", ""),
                    "last_album_sync": state.get("last_album_sync", 0),
                    "last_album_sync_result": state.get("last_album_sync_result"),
                },
                "config": config_public(config),
                "source": worker.source_status(),
                "access": worker.access_policy().to_dict(),
                "frame_url": "/admin/api/frame",
                "display": display_health(config.state_dir, state, time.time()),
            })
        elif path == "/admin/api/config":
            self._send_json({"schema": CONFIG_SCHEMA, **worker.override_settings()})
        elif path == "/admin/api/source":
            self._send_json(worker.source_status())
        elif path == "/admin/api/access":
            policy = worker.access_policy()
            decision = policy.evaluate(self._peer_ip(), self._headers_dict())
            self._send_json(
                {
                    **policy.to_dict(),
                    "base": worker.base_access_policy.to_dict(),
                    "overrides": worker.access_policy_overrides(),
                    "caller": {"ip": decision.client_ip, "country": decision.country},
                }
            )
        elif path == "/admin/api/crop":
            self._send_json(crop_targets(worker))
        elif path.startswith("/admin/api/crop/image/"):
            serve_crop_image(self, path.rsplit("/", 1)[1])
        elif path == "/admin/api/openapi.json":
            self._send_json(_openapi())
        elif path == "/admin/api/frame":
            self._serve_frame()
        else:
            self._send_error_json("not found", 404)

    def _handle_api_write(self, path: str) -> None:
        worker = self.worker
        route = self.command, path
        if route == ("PATCH", "/admin/api/crop"):
            save_crop(self)
            return
        if route in {
            ("PATCH", "/admin/api/config"),
            ("POST", "/admin/api/config"),
            ("PUT", "/admin/api/source"),
            ("PUT", "/admin/api/access"),
        }:
            if self.headers.get_content_type() != "application/json":
                self._send_error_json("expected application/json", 415)
                return
            try:
                body = self._read_json_body()
                if path == "/admin/api/source":
                    result = worker.set_source(body)
                elif path == "/admin/api/access":
                    result = {
                        "ok": True,
                        "access": worker.update_access_policy(
                            body, peer_ip=self._peer_ip(), headers=self._headers_dict()
                        ),
                    }
                else:
                    result = {"ok": True, "values": worker.update_overrides(body)}
            except (ValueError, TypeError) as exc:
                self._send_error_json(str(exc), 400)
                return
            self._send_json(result)
        elif self.command == "POST" and path in {"/admin/api/ops/scan", "/admin/api/ops/sync"}:
            sync = path.endswith("/sync")
            if sync and worker.source_status()["mode"] != "icloud":
                self._send_error_json("configure an iCloud Shared Album first", 409)
                return
            worker.request_run(force_sync=sync)
            self._send_json({"ok": True, "message": "sync queued" if sync else "scan queued"}, 202)
        else:
            self._send_error_json("not found", 404)

    def _serve_frame(self) -> None:
        worker = self.worker
        state = load_json(worker.state_path, {})
        frame_rel = str(state.get("published_frame") or "")
        if not PUBLISHED_FRAME_RE.fullmatch(frame_rel):
            self._send_error_json("no frame published yet", 404)
            return
        frame_path = worker.public_dir / frame_rel
        if not frame_path.is_file():
            self._send_error_json("frame file missing", 404)
            return
        try:
            data = frame_path.read_bytes()
        except OSError:
            self._send_error_json("cannot read frame", 500)
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self._send_private_headers()
        self.end_headers()
        self.wfile.write(data)


def _openapi() -> dict[str, Any]:
    fields = {}
    types = {"int": "integer", "float": "number", "bool": "boolean"}
    for field in CONFIG_SCHEMA:
        if field["type"] == "choice":
            schema = {"enum": [*field["choices"], None]}
        else:
            schema = {"type": [types[field["type"]], "null"]}
            if "min" in field:
                schema.update(minimum=field["min"], maximum=field["max"])
        fields[field["key"]] = {**schema, "description": field["help"]}

    def operation(summary, status="200", schema=None, conflict=None):
        result = {
            "summary": summary,
            "responses": {
                status: {"description": "Accepted" if status == "202" else "Success"},
                "401": {"description": "Valid API token or admin session required"},
            },
        }
        if schema is not None:
            result["requestBody"] = {
                "required": True,
                "content": {"application/json": {"schema": schema}},
            }
            result["responses"]["400"] = {"description": "Invalid settings"}
        if conflict:
            result["responses"]["409"] = {"description": conflict}
        return result

    return {
        "openapi": "3.1.0",
        "info": {"title": "FrameFeed Admin", "version": "1.0.0"},
        "servers": [{"url": "/admin/api"}],
        "components": {
            "securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}},
        },
        "security": [{"bearerAuth": []}],
        "paths": {
            "/status": {"get": operation("Read worker health, frame metadata, and source status")},
            "/config": {
                "get": operation("Read the settings schema, values, overrides, and defaults"),
                "patch": operation(
                    "Update selected settings. Pass null to reset a setting.",
                    schema={"type": "object", "properties": fields, "additionalProperties": False},
                ),
            },
            "/source": {
                "get": operation("Read the active source and whether it is configured"),
                "put": operation(
                    "Select the local folder or configure an Apple Shared Album",
                    schema={
                        "type": "object",
                        "required": ["mode"],
                        "properties": {
                            "mode": {"enum": ["local", "icloud"]},
                            "album_url": {
                                "type": "string",
                                "format": "uri",
                                "writeOnly": True,
                                "description": (
                                    "Apple Public Website URL. Omit to keep the current album."
                                ),
                            },
                        },
                        "additionalProperties": False,
                    },
                ),
            },
            "/access": {
                "get": operation("Read IP/CIDR and country allowlist/blocklist rules"),
                "put": operation(
                    "Update IP/CIDR and country allowlist/blocklist rules (with lockout guard)",
                    schema={
                        "type": "object",
                        "properties": {
                            "allow_ips": {"type": ["array", "string", "null"]},
                            "deny_ips": {"type": ["array", "string", "null"]},
                            "allow_countries": {"type": ["array", "string", "null"]},
                            "deny_countries": {"type": ["array", "string", "null"]},
                        },
                        "additionalProperties": False,
                    },
                ),
            },
            "/frame": {"get": operation("Download the currently rendered JPEG")},
            "/ops/scan": {"post": operation("Queue a photo scan", "202")},
            "/ops/sync": {
                "post": operation("Queue an album sync", "202", conflict="No album is configured"),
            },
        },
    }


def build_handler(worker: Worker) -> type[BaseHTTPRequestHandler]:
    class Handler(_AdminHandler):
        pass

    Handler.worker = worker
    return Handler


def start_admin_server(worker: Worker) -> threading.Thread | None:
    config = worker.config
    password = _read_admin_password(config)
    has_access_policy = worker.access_policy().is_active
    if (
        not password
        and not _read_api_token()
        and not config.admin_lan_bypass
        and not has_access_policy
    ):
        LOG.info("Admin server disabled: no admin credentials configured")
        return None
    port = config.admin_port
    handler = build_handler(worker)
    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), handler)
    except OSError as exc:
        LOG.warning("Admin server could not bind to port %d: %s", port, exc)
        return None
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    LOG.info("Admin server listening on port %d", port)
    return thread


_SPA_HTML = (Path(__file__).with_name("assets") / "admin.html").read_text(encoding="utf-8")
