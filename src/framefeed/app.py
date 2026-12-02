#!/usr/bin/env python3
"""Build a private, static e-paper photo frame from a photo folder.

The worker optionally mirrors an Apple iCloud Shared Album that has its
"Public Website" switch enabled. It never exposes the album URL, original
filenames, or source directory through the generated site.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import io
import ipaddress
import json
import logging
import math
import os
import re
import shutil
import signal
import sys
import tempfile
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import cv2
import numpy as np
import requests
from PIL import ExifTags, Image, ImageFilter, ImageOps
from pillow_heif import register_heif_opener

from framefeed import crop_v2
from framefeed.access import AccessPolicy, render_nginx_access_conf
from framefeed.kiosk import KIOSK_VERSION, kiosk_html

from .age_captions import CAPTION_VERSION, age_caption
from .diptych import PAIRING_VERSION, DiptychPicker, record_diptych, render_diptych
from .frameops import manual_crop, saved_crops
from .layout_balance import pairing_allowed, record_rotation_layout
from .matte import white_matte_box
from .then_and_now import choose_then_and_now, record_then_and_now

register_heif_opener()

LOG = logging.getLogger("framefeed")
USER_AGENT = "FrameFeed/0.1 (+https://github.com/rohanpandula/framefeed)"
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp"}
SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{48,128}$")
PUBLISHED_FRAME_RE = re.compile(r"frames/frame-[0-9a-f]{16}\.jpg")
ALBUM_ID_RE = re.compile(r"^[A-Za-z0-9_-]{5,128}$")
ASSET_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,200}$")
MAX_ASSET_BYTES = 100 * 1024 * 1024
DEFAULT_JPEG_QUALITY = 88
DEFAULT_BLUR_RADIUS = 56
DEFAULT_RECENCY_BOOST = 6.0
DEFAULT_RECENCY_DECAY_DAYS = 21.0
DEFAULT_REPEAT_WINDOW = 24
MAX_REPEAT_WINDOW = 1000
MAX_FEATURED_QUEUE = 12
BULK_IMPORT_MIN_PHOTOS = 50


def utc_now() -> float:
    return time.time()


def atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False
    ) as handle:
        json.dump(value, handle, indent=2, sort_keys=True)
        handle.write("\n")
        temporary = Path(handle.name)
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def atomic_text(path: Path, value: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False
    ) as handle:
        handle.write(value)
        temporary = Path(handle.name)
    os.chmod(temporary, mode)
    temporary.replace(path)


def load_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else default
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def read_secret(path: Path) -> str:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(f"cannot read secret file: {path}") from exc
    if not SECRET_RE.fullmatch(value):
        raise RuntimeError("frame path secret must be 48-128 URL-safe characters")
    return value


def read_optional_secret(path: Path) -> str | None:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RuntimeError(f"cannot read optional secret file: {path}") from exc
    return value or None


@dataclass(frozen=True)
class Config:
    photo_dir: Path
    site_root: Path
    state_dir: Path
    frame_secret_file: Path
    album_url_file: Path
    width: int = 1200
    height: int = 1600
    rotation_degrees: int = 0
    rotation_seconds: int = 3600
    new_photo_hold_seconds: int = 3900
    scan_interval_seconds: int = 300
    album_sync_interval_seconds: int = 900
    jpeg_quality: int = DEFAULT_JPEG_QUALITY
    blur_radius: int = DEFAULT_BLUR_RADIUS
    face_detector: str = "yunet"
    face_model_path: Path = Path("/app/models/face_detection_yunet_2023mar.onnx")
    face_analysis_url: str = ""
    face_model: str = "buffalo_l"
    face_min_score: float = 0.60
    face_margin_ratio: float = 0.75
    min_crop_retained_fraction: float = 0.0
    min_face_retained_fraction: float = 0.0
    analysis_batch_size: int = 8
    trim_white_matte: bool = False
    diptych_age_captions: bool = True
    then_and_now_enabled: bool = True
    advanced_crop: bool = False
    batch_mode: str = "every_cycle"
    batch_hour: int = 3
    batch_interval_seconds: int = 86400
    admin_password_file: Path = Path("/run/secrets/admin_password")
    admin_lan_bypass: bool = False
    admin_lan_cidr: str = ""
    admin_lan_host: str = ""
    admin_port: int = 9120
    recency_boost: float = DEFAULT_RECENCY_BOOST
    recency_decay_days: float = DEFAULT_RECENCY_DECAY_DAYS
    repeat_window: int = DEFAULT_REPEAT_WINDOW

    @classmethod
    def from_environment(cls) -> Config:
        return cls(
            photo_dir=Path(os.getenv("PHOTO_DIR", "/photos")),
            site_root=Path(os.getenv("SITE_ROOT", "/site")),
            state_dir=Path(os.getenv("STATE_DIR", "/state")),
            frame_secret_file=Path(os.getenv("FRAME_SECRET_FILE", "/run/secrets/frame_path")),
            album_url_file=Path(
                os.getenv(
                    "ICLOUD_SHARED_ALBUM_URL_FILE",
                    "/run/secrets/icloud_shared_album_url",
                )
            ),
            width=int(os.getenv("FRAME_WIDTH", "1200")),
            height=int(os.getenv("FRAME_HEIGHT", "1600")),
            rotation_degrees=int(os.getenv("FRAME_ROTATION", "0")),
            rotation_seconds=int(os.getenv("ROTATION_SECONDS", "3600")),
            new_photo_hold_seconds=int(os.getenv("NEW_PHOTO_HOLD_SECONDS", "3900")),
            scan_interval_seconds=int(os.getenv("SCAN_INTERVAL_SECONDS", "300")),
            album_sync_interval_seconds=int(os.getenv("ALBUM_SYNC_INTERVAL_SECONDS", "900")),
            jpeg_quality=int(os.getenv("JPEG_QUALITY", str(DEFAULT_JPEG_QUALITY))),
            blur_radius=int(os.getenv("BLUR_RADIUS", str(DEFAULT_BLUR_RADIUS))),
            face_detector=os.getenv("FACE_DETECTOR", "yunet").strip().lower(),
            face_model_path=Path(
                os.getenv(
                    "FACE_MODEL_PATH",
                    "/app/models/face_detection_yunet_2023mar.onnx",
                )
            ),
            face_analysis_url=os.getenv("FACE_ANALYSIS_URL", "").strip(),
            face_model=os.getenv("FACE_MODEL", "buffalo_l").strip(),
            face_min_score=float(os.getenv("FACE_MIN_SCORE", "0.60")),
            face_margin_ratio=float(os.getenv("FACE_MARGIN_RATIO", "0.75")),
            min_crop_retained_fraction=float(os.getenv("MIN_CROP_RETAINED_FRACTION", "0.0")),
            min_face_retained_fraction=float(os.getenv("MIN_FACE_CROP_RETAINED_FRACTION", "0.0")),
            analysis_batch_size=int(os.getenv("ANALYSIS_BATCH_SIZE", "8")),
            trim_white_matte=os.getenv("FRAME_TRIM_WHITE_MATTE", "0").strip().lower()
            in {"1", "true", "yes"},
            diptych_age_captions=os.getenv("FRAME_DIPTYCH_AGE_CAPTIONS", "1").strip().lower()
            not in {"0", "false", "no"},
            then_and_now_enabled=os.getenv("FRAME_THEN_AND_NOW_ENABLED", "1").strip().lower()
            not in {"0", "false", "no"},
            advanced_crop=os.getenv("ADVANCED_CROP", "0").strip().lower() in {"1", "true", "yes"},
            batch_mode=os.getenv("BATCH_MODE", "every_cycle").strip().lower(),
            batch_hour=int(os.getenv("BATCH_HOUR", "3")),
            batch_interval_seconds=int(os.getenv("BATCH_INTERVAL_SECONDS", "86400")),
            admin_password_file=Path(
                os.getenv("ADMIN_PASSWORD_FILE", "/run/secrets/admin_password")
            ),
            admin_lan_bypass=os.getenv("ADMIN_LAN_BYPASS", "0").strip().lower()
            in {"1", "true", "yes"},
            admin_lan_cidr=os.getenv("ADMIN_LAN_CIDR", "").strip(),
            admin_lan_host=os.getenv("ADMIN_LAN_HOST", "").strip().lower(),
            admin_port=int(os.getenv("ADMIN_PORT", "9120")),
            recency_boost=float(os.getenv("RECENCY_BOOST", str(DEFAULT_RECENCY_BOOST))),
            recency_decay_days=float(
                os.getenv("RECENCY_DECAY_DAYS", str(DEFAULT_RECENCY_DECAY_DAYS))
            ),
            repeat_window=int(os.getenv("REPEAT_WINDOW", str(DEFAULT_REPEAT_WINDOW))),
        )

    def validate(self) -> None:
        if not 100 <= self.width <= 10000 or not 100 <= self.height <= 10000:
            raise RuntimeError("frame dimensions must be between 100 and 10000 pixels")
        if self.rotation_degrees not in {0, 90, 180, 270}:
            raise RuntimeError("frame rotation must be 0, 90, 180, or 270 degrees")
        if self.rotation_seconds < 300:
            raise RuntimeError("rotation interval must be at least 5 minutes")
        if self.new_photo_hold_seconds < 300:
            raise RuntimeError("new-photo hold must be at least 5 minutes")
        if self.scan_interval_seconds < 30:
            raise RuntimeError("scan interval must be at least 30 seconds")
        if self.album_sync_interval_seconds < 60:
            raise RuntimeError("album sync interval must be at least 60 seconds")
        if not 50 <= self.jpeg_quality <= 95:
            raise RuntimeError("JPEG quality must be between 50 and 95")
        if not 0 <= self.blur_radius <= 256:
            raise RuntimeError("blur radius must be between 0 and 256 pixels")
        if not 0 <= self.recency_boost <= 100:
            raise RuntimeError("recency boost must be between 0 and 100")
        if not 0.25 <= self.recency_decay_days <= 3650:
            raise RuntimeError("recency decay must be between 0.25 and 3650 days")
        if not 0 <= self.repeat_window <= MAX_REPEAT_WINDOW:
            raise RuntimeError(f"repeat window must be between 0 and {MAX_REPEAT_WINDOW} photos")
        if not 0.05 <= self.face_min_score <= 1:
            raise RuntimeError("face detection score must be between 0.05 and 1")
        if not 0 <= self.face_margin_ratio <= 3:
            raise RuntimeError("face margin ratio must be between 0 and 3")
        if not 0 <= self.min_crop_retained_fraction <= 1:
            raise RuntimeError("minimum retained crop fraction must be between 0 and 1")
        if not 0 <= self.min_face_retained_fraction <= 1:
            raise RuntimeError("minimum retained face-crop fraction must be between 0 and 1")
        if not 0 <= self.analysis_batch_size <= 100:
            raise RuntimeError("analysis batch size must be between 0 and 100")
        if self.batch_mode not in {"every_cycle", "scheduled"}:
            raise RuntimeError("batch mode must be every_cycle or scheduled")
        if not 0 <= self.batch_hour <= 23:
            raise RuntimeError("batch hour must be between 0 and 23")
        if self.batch_interval_seconds < 3600:
            raise RuntimeError("batch interval must be at least 3600 seconds")
        if not 1024 <= self.admin_port <= 65535:
            raise RuntimeError("admin port must be between 1024 and 65535")
        if self.admin_lan_bypass:
            if not self.admin_lan_host or not self.admin_lan_cidr:
                raise RuntimeError("LAN bypass requires ADMIN_LAN_HOST and ADMIN_LAN_CIDR")
            try:
                network = ipaddress.ip_network(self.admin_lan_cidr)
            except ValueError as exc:
                raise RuntimeError("ADMIN_LAN_CIDR must be a valid network") from exc
            if not network.is_private:
                raise RuntimeError("ADMIN_LAN_CIDR must be a private network")
        if self.face_detector not in {"yunet", "immich", "none"}:
            raise RuntimeError("face detector must be yunet, immich, or none")
        if self.face_detector == "immich" and not self.face_analysis_url:
            raise RuntimeError("FACE_ANALYSIS_URL is required with FACE_DETECTOR=immich")


CONFIG_SCHEMA: list[dict[str, Any]] = [
    {
        "key": "width",
        "label": "Frame width",
        "group": "display",
        "type": "int",
        "min": 100,
        "max": 10000,
        "unit": "px",
        "help": "Rendered frame width in pixels.",
    },
    {
        "key": "height",
        "label": "Frame height",
        "group": "display",
        "type": "int",
        "min": 100,
        "max": 10000,
        "unit": "px",
        "help": "Rendered frame height in pixels.",
    },
    {
        "key": "rotation_degrees",
        "label": "Rotation",
        "group": "display",
        "type": "choice",
        "choices": [0, 90, 180, 270],
        "unit": "deg",
        "help": "Clockwise rotation applied to the rendered frame.",
    },
    {
        "key": "jpeg_quality",
        "label": "JPEG quality",
        "group": "display",
        "type": "int",
        "min": 50,
        "max": 95,
        "help": "Output JPEG quality.",
    },
    {
        "key": "blur_radius",
        "label": "Background blur",
        "group": "display",
        "type": "int",
        "min": 0,
        "max": 256,
        "unit": "px",
        "help": "Blur applied to the background when the full photo needs to fit.",
    },
    {
        "key": "rotation_seconds",
        "label": "Rotation interval",
        "group": "timing",
        "type": "int",
        "min": 300,
        "max": 86400,
        "unit": "s",
        "help": "How long a normal photo stays on the wall.",
    },
    {
        "key": "new_photo_hold_seconds",
        "label": "New photo hold",
        "group": "timing",
        "type": "int",
        "min": 300,
        "max": 86400,
        "unit": "s",
        "help": "How long a newly discovered photo is featured.",
    },
    {
        "key": "scan_interval_seconds",
        "label": "Scan interval",
        "group": "timing",
        "type": "int",
        "min": 30,
        "max": 86400,
        "unit": "s",
        "help": "How often the worker scans the photo folder.",
    },
    {
        "key": "recency_boost",
        "label": "Recent photo boost",
        "group": "timing",
        "type": "float",
        "min": 0.0,
        "max": 100.0,
        "help": "Extra selection weight for a new photo. Zero gives all photos equal weight.",
    },
    {
        "key": "recency_decay_days",
        "label": "Recency decay",
        "group": "timing",
        "type": "float",
        "min": 0.25,
        "max": 3650.0,
        "unit": "days",
        "help": "How long the boost lasts. Larger values favor recent photos for longer.",
    },
    {
        "key": "repeat_window",
        "label": "Repeat window",
        "group": "timing",
        "type": "int",
        "min": 0,
        "max": MAX_REPEAT_WINDOW,
        "unit": "photos",
        "help": "Number of recently displayed photos to skip when other choices exist.",
    },
    {
        "key": "face_detector",
        "label": "Face detector",
        "group": "cropping",
        "type": "choice",
        "choices": ["yunet", "immich", "none"],
        "help": "yunet = local Basic; immich = remote Advanced; none = no cropping.",
    },
    {
        "key": "advanced_crop",
        "label": "Advanced crop algorithm",
        "group": "cropping",
        "type": "bool",
        "help": "Use the subject-zoom cropper (crop-v2) instead of the basic face-safe crop.",
    },
    {
        "key": "face_margin_ratio",
        "label": "Face margin",
        "group": "cropping",
        "type": "float",
        "min": 0.0,
        "max": 3.0,
        "help": "Protective margin around detected faces, as a multiple of face size.",
    },
    {
        "key": "face_min_score",
        "label": "Face confidence",
        "group": "cropping",
        "type": "float",
        "min": 0.05,
        "max": 1.0,
        "help": "Minimum detector confidence to accept a face.",
    },
    {
        "key": "min_crop_retained_fraction",
        "label": "Min retained crop",
        "group": "cropping",
        "type": "float",
        "min": 0.0,
        "max": 1.0,
        "help": "Fall back to the whole photo if a crop would keep less than this.",
    },
    {
        "key": "min_face_retained_fraction",
        "label": "Min retained face crop",
        "group": "cropping",
        "type": "float",
        "min": 0.0,
        "max": 1.0,
        "help": "Stricter retained fraction when faces are present.",
    },
    {
        "key": "batch_mode",
        "label": "Batch analysis mode",
        "group": "batch",
        "type": "choice",
        "choices": ["every_cycle", "scheduled"],
        "help": "every_cycle analyses a few photos each scan; scheduled runs one batch on a timer.",
    },
    {
        "key": "analysis_batch_size",
        "label": "Batch size",
        "group": "batch",
        "type": "int",
        "min": 0,
        "max": 100,
        "help": "Photos analysed per batch run. 0 disables background analysis.",
    },
    {
        "key": "batch_hour",
        "label": "Daily batch hour",
        "group": "batch",
        "type": "int",
        "min": 0,
        "max": 23,
        "unit": "h",
        "help": "When batch_mode is scheduled, the local hour (0-23) to run the daily batch.",
    },
    {
        "key": "batch_interval_seconds",
        "label": "Batch interval",
        "group": "batch",
        "type": "int",
        "min": 3600,
        "max": 604800,
        "unit": "s",
        "help": "Minimum seconds between scheduled batch runs.",
    },
    {
        "key": "album_sync_interval_seconds",
        "label": "Album sync interval",
        "group": "sync",
        "type": "int",
        "min": 60,
        "max": 604800,
        "unit": "s",
        "help": "How often the Shared Album mirror refreshes.",
    },
]

OVERRIDEABLE_KEYS = {field["key"] for field in CONFIG_SCHEMA}


def coerce_override(key: str, value: Any, base: Config) -> Any:
    field = next((f for f in CONFIG_SCHEMA if f["key"] == key), None)
    if field is None:
        raise ValueError(f"unknown config key: {key}")
    ftype = field["type"]
    if ftype == "bool":
        if isinstance(value, bool):
            coerced = value
        elif isinstance(value, str):
            value = value.strip().lower()
            if value not in {"0", "1", "false", "true", "no", "yes"}:
                raise ValueError(f"{key} must be a boolean")
            coerced = value in {"1", "true", "yes"}
        elif isinstance(value, int) and value in {0, 1}:
            coerced = bool(value)
        else:
            raise ValueError(f"{key} must be a boolean")
    elif ftype == "int":
        if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
            raise ValueError(f"{key} must be an integer")
        coerced = int(value)
    elif ftype == "float":
        coerced = float(value)
        if isinstance(value, bool) or not math.isfinite(coerced):
            raise ValueError(f"{key} must be a finite number")
    elif ftype == "choice":
        coerced = value
        if isinstance(coerced, bool) or coerced not in field["choices"]:
            raise ValueError(f"{key} must be one of {field['choices']}")
    else:
        coerced = value
    current = getattr(base, key)
    if isinstance(current, bool) and ftype != "bool":
        coerced = bool(coerced)
    elif (
        isinstance(current, int)
        and not isinstance(current, bool)
        and ftype not in {"int", "choice"}
    ):
        coerced = int(coerced)
    elif isinstance(current, float) and ftype not in {"float", "choice"}:
        coerced = float(coerced)
    if "min" in field and coerced < field["min"]:
        raise ValueError(f"{key} must be at least {field['min']}")
    if "max" in field and coerced > field["max"]:
        raise ValueError(f"{key} must be at most {field['max']}")
    return coerced


def load_overrides(path: Path) -> dict[str, Any]:
    value = load_json(path, {})
    return {k: v for k, v in value.items() if k in OVERRIDEABLE_KEYS}


def save_overrides(path: Path, overrides: dict[str, Any]) -> None:
    atomic_json(path, {k: v for k, v in sorted(overrides.items()) if k in OVERRIDEABLE_KEYS})


def config_with_overrides(base: Config, overrides: dict[str, Any]) -> Config:
    changes: dict[str, Any] = {}
    for key, value in overrides.items():
        if key in OVERRIDEABLE_KEYS:
            changes[key] = coerce_override(key, value, base)
    if not changes:
        return base
    return dataclasses_replace(base, **changes)


def dataclasses_replace(instance: Config, **changes: Any) -> Config:
    from dataclasses import replace

    return replace(instance, **changes)


def config_public(config: Config) -> dict[str, Any]:
    return {field["key"]: getattr(config, field["key"]) for field in CONFIG_SCHEMA}


def parse_shared_album_id(url: str) -> str:
    try:
        parsed = urlparse(url.strip())
        apple_url = (
            parsed.scheme == "https"
            and parsed.hostname in {"www.icloud.com", "icloud.com"}
            and parsed.port in {None, 443}
            and parsed.username is None
        )
    except ValueError:
        apple_url = False
    if not apple_url:
        raise ValueError("expected an https://www.icloud.com/sharedalbum/... URL")
    path = re.fullmatch(r"/sharedalbum(?:/([^/]+))?/?", parsed.path, re.IGNORECASE)
    if path is None:
        raise ValueError("URL is not an iCloud Shared Album public website")
    album_id = parsed.fragment or path[1] or ""
    album_id = unquote(album_id).strip()
    if not ALBUM_ID_RE.fullmatch(album_id):
        raise ValueError("iCloud Shared Album URL does not contain a valid album ID")
    return album_id


def _post_json(session: requests.Session, url: str, body: dict[str, Any]) -> dict[str, Any]:
    response = session.post(
        url,
        json=body,
        timeout=(10, 45),
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
    )
    response.raise_for_status()
    value = response.json()
    if not isinstance(value, dict):
        raise RuntimeError("unexpected non-object response from iCloud")
    return value


def _best_derivative(photo: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    candidates: list[tuple[int, int, str, dict[str, Any]]] = []
    derivatives = photo.get("derivatives") or {}
    if not isinstance(derivatives, dict):
        return None
    for derivative in derivatives.values():
        if not isinstance(derivative, dict):
            continue
        checksum = str(derivative.get("checksum") or "")
        if not checksum:
            continue
        try:
            size = int(derivative.get("fileSize") or 0)
            pixels = int(derivative.get("width") or 0) * int(derivative.get("height") or 0)
        except (TypeError, ValueError):
            size, pixels = 0, 0
        candidates.append((size, pixels, checksum, derivative))
    if not candidates:
        return None
    _, _, checksum, derivative = max(candidates)
    return checksum, derivative


def _asset_url_map(value: dict[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}
    items = value.get("items") or {}
    if isinstance(items, dict):
        iterable = items.items()
    elif isinstance(items, list):
        iterable = ((str(index), item) for index, item in enumerate(items))
    else:
        iterable = []
    for key, item in iterable:
        if not isinstance(item, dict):
            continue
        location = str(item.get("url_location") or "").lower()
        path = str(item.get("url_path") or "")
        trusted_host = location.endswith((".icloud.com", ".icloud-content.com"))
        trusted_host = trusted_host or location in {"icloud.com", "icloud-content.com"}
        if trusted_host and re.fullmatch(r"[a-z0-9.-]+", location) and path.startswith("/"):
            result[str(key)] = f"https://{location}{path}"
    return result


def sync_shared_album(
    album_url: str,
    destination: Path,
    manifest_path: Path,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """Mirror still images from an iCloud Shared Album public website."""
    album_id = parse_shared_album_id(album_url)
    destination.mkdir(parents=True, exist_ok=True)
    session = session or requests.Session()
    base = f"https://p01-sharedstreams.icloud.com/{album_id}/sharedstreams"
    stream = _post_json(session, f"{base}/webstream", {"streamCtag": None})
    redirected_host = stream.get("X-Apple-MMe-Host")
    if redirected_host:
        host = str(redirected_host).strip()
        if not re.fullmatch(r"[A-Za-z0-9.-]+\.icloud\.com", host):
            raise RuntimeError("iCloud returned an invalid redirect host")
        base = f"https://{host}/{album_id}/sharedstreams"
        stream = _post_json(session, f"{base}/webstream", {"streamCtag": None})

    photos = stream.get("photos") or []
    if not isinstance(photos, list):
        raise RuntimeError("iCloud response did not contain a photo list")

    photo_by_guid: dict[str, dict[str, Any]] = {}
    wanted_checksum: dict[str, str] = {}
    for photo in photos:
        if not isinstance(photo, dict):
            continue
        guid = str(photo.get("photoGuid") or "")
        best = _best_derivative(photo)
        if ASSET_ID_RE.fullmatch(guid) and best:
            checksum, _ = best
            photo_by_guid[guid] = photo
            wanted_checksum[guid] = checksum

    urls_by_checksum: dict[str, str] = {}
    guids = list(photo_by_guid)
    for offset in range(0, len(guids), 100):
        batch = guids[offset : offset + 100]
        response = _post_json(session, f"{base}/webasseturls", {"photoGuids": batch})
        urls_by_checksum.update(_asset_url_map(response))

    previous = load_json(manifest_path, {"assets": {}})
    previous_assets = previous.get("assets") or {}
    current_assets: dict[str, dict[str, Any]] = {}
    downloaded = 0
    for guid, photo in photo_by_guid.items():
        checksum = wanted_checksum[guid]
        url = urls_by_checksum.get(checksum)
        if not url:
            # Some API variants use a URL-map key containing the checksum.
            url = next(
                (candidate for key, candidate in urls_by_checksum.items() if checksum in key),
                None,
            )
        if not url:
            LOG.warning("Skipping an album item whose download URL is unavailable")
            continue

        old_candidate = previous_assets.get(guid) if isinstance(previous_assets, dict) else None
        old_asset = old_candidate if isinstance(old_candidate, dict) else None
        old_filename = str((old_asset or {}).get("filename") or "")
        old_path = (
            destination / old_filename
            if old_filename and Path(old_filename).name == old_filename
            else None
        )
        if old_asset and old_asset.get("checksum") == checksum and old_path and old_path.is_file():
            filename = old_filename
        else:
            response = session.get(
                url,
                stream=True,
                timeout=(10, 120),
                headers={"User-Agent": USER_AGENT},
            )
            response.raise_for_status()
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
            extension = {
                "image/jpeg": ".jpg",
                "image/png": ".png",
                "image/heic": ".heic",
                "image/heif": ".heif",
                "image/webp": ".webp",
            }.get(content_type, ".jpg")
            if content_type and not content_type.startswith("image/"):
                LOG.info("Skipping a non-image asset from the shared album")
                continue
            filename = f"{guid}{extension}"
            target = destination / filename
            with tempfile.NamedTemporaryFile(dir=destination, delete=False) as handle:
                temporary = Path(handle.name)
                total = 0
                try:
                    for chunk in response.iter_content(1024 * 1024):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > MAX_ASSET_BYTES:
                            raise RuntimeError("iCloud image exceeds the 100 MB safety limit")
                        handle.write(chunk)
                    handle.flush()
                    os.fsync(handle.fileno())
                except Exception:
                    temporary.unlink(missing_ok=True)
                    raise
            try:
                with Image.open(temporary) as downloaded_image:
                    downloaded_image.verify()
                os.chmod(temporary, 0o640)
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)
            downloaded += 1

        current_assets[guid] = {
            "checksum": checksum,
            "filename": filename,
            "date_created": photo.get("dateCreated"),
        }

    # Removed album items are archived, never destructively deleted.
    stale = (
        set(previous_assets) - set(current_assets) if isinstance(previous_assets, dict) else set()
    )
    if stale:
        archive = destination / ".removed" / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        archive.mkdir(parents=True, exist_ok=True)
        for guid in stale:
            stale_candidate = previous_assets.get(guid)
            stale_asset = stale_candidate if isinstance(stale_candidate, dict) else {}
            filename = str(stale_asset.get("filename") or "")
            source = destination / filename
            if filename and Path(filename).name == filename and source.is_file():
                shutil.move(str(source), archive / source.name)

    manifest = {
        "album_id_hash": hashlib.sha256(album_id.encode()).hexdigest(),
        "assets": current_assets,
        "last_sync": utc_now(),
    }
    atomic_json(manifest_path, manifest)
    return {"assets": len(current_assets), "downloaded": downloaded, "removed": len(stale)}


def image_inventory(photo_dir: Path, namespace: str = "") -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    if not photo_dir.exists():
        return result
    for path in photo_dir.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        if ".removed" in path.parts:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        relative = path.relative_to(photo_dir).as_posix()
        identity = f"{relative}\0{stat.st_size}"
        if namespace:
            identity = f"{namespace}\0{identity}"
        stable_id = hashlib.sha256(identity.encode("utf-8", "surrogateescape")).hexdigest()
        result.append(
            {
                "id": stable_id,
                "path": path,
                "mtime": stat.st_mtime,
                "relative": relative,
            }
        )
    return result


def add_shared_album_dates(inventory: list[dict[str, Any]], manifest_path: Path) -> None:
    manifest = load_json(manifest_path, {})
    assets = manifest.get("assets") or {}
    dates_by_filename: dict[str, float] = {}
    if isinstance(assets, dict):
        for asset in assets.values():
            if not isinstance(asset, dict):
                continue
            filename = str(asset.get("filename") or "")
            raw_date = str(asset.get("date_created") or "")
            if not filename or not raw_date:
                continue
            try:
                parsed = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
            except ValueError:
                continue
            dates_by_filename[filename] = parsed.timestamp()
    for item in inventory:
        timestamp = dates_by_filename.get(item["relative"])
        if timestamp is not None:
            item["date_created"] = timestamp


def exif_capture_timestamp(path: Path) -> float | None:
    try:
        with Image.open(path) as image:
            exif = image.getexif()
            exif_ifd = exif.get_ifd(ExifTags.IFD.Exif)
            raw = (
                exif_ifd.get(ExifTags.Base.DateTimeOriginal)
                or exif_ifd.get(ExifTags.Base.DateTimeDigitized)
                or exif.get(ExifTags.Base.DateTime)
            )
    except (OSError, ValueError, SyntaxError, TypeError, Image.DecompressionBombError):
        return None
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(cleaned[:19], fmt).replace(tzinfo=UTC).timestamp()
        except ValueError:
            continue
    return None


def add_exif_capture_dates(
    inventory: list[dict[str, Any]],
    cache: dict[tuple[str, float], float | None] | None = None,
) -> None:
    active_keys: set[tuple[str, float]] = set()
    for item in inventory:
        if item.get("date_created"):
            continue
        key = (item["id"], float(item.get("mtime") or 0))
        active_keys.add(key)
        if cache is not None and key in cache:
            timestamp = cache[key]
        else:
            path = item.get("path")
            timestamp = exif_capture_timestamp(path) if isinstance(path, Path) else None
            if cache is not None:
                cache[key] = timestamp
        if timestamp is not None:
            item["date_created"] = timestamp
    if cache is not None and len(cache) > len(active_keys) + 256:
        for stale in list(cache):
            if stale not in active_keys:
                del cache[stale]


def update_inventory_state(
    state: dict[str, Any], inventory: list[dict[str, Any]], now: float, hold_seconds: int
) -> dict[str, Any]:
    seen = state.setdefault("seen", {})
    current_ids = {item["id"] for item in inventory}
    is_bootstrap = not seen
    new_items = [item for item in inventory if item["id"] not in seen]
    for item in inventory:
        seen.setdefault(item["id"], now)
    # Bound state growth without losing the current inventory.
    for stale_id in list(seen):
        if stale_id not in current_ids and now - float(seen[stale_id]) > 90 * 86400:
            del seen[stale_id]

    featured = state.get("featured") or {}
    featured_id = str(featured.get("id") or "")
    featured_active = featured_id in current_ids and float(featured.get("until") or 0) > now
    active_id = featured_id if featured_active else ""
    queue = list(
        dict.fromkeys(
            str(item_id)
            for item_id in (state.get("featured_queue") or [])
            if str(item_id) in current_ids and str(item_id) != active_id
        )
    )

    is_bulk_import = is_bootstrap or (
        len(new_items) >= BULK_IMPORT_MIN_PHOTOS and len(new_items) * 2 >= len(inventory)
    )
    if new_items:
        if is_bulk_import:
            state["recency_baseline_cutoff"] = now
            newest = max(new_items, key=lambda item: (item["mtime"], item["id"]))
            state["featured"] = {
                "id": newest["id"],
                "until": now + hold_seconds,
                "bootstrap": is_bootstrap,
            }
            featured_active = True
            queue = []
        else:
            ordered = sorted(new_items, key=lambda item: (item["mtime"], item["id"]))
            for item in ordered[-MAX_FEATURED_QUEUE:]:
                item_id = item["id"]
                if item_id != active_id and item_id not in queue:
                    queue.append(item_id)
            queue = queue[-MAX_FEATURED_QUEUE:]

    if not featured_active and queue:
        next_id = queue.pop(0)
        state["featured"] = {
            "id": next_id,
            "until": now + hold_seconds,
            "bootstrap": False,
        }

    if queue:
        state["featured_queue"] = queue
    else:
        state.pop("featured_queue", None)
    return state


def choose_photo(
    inventory: list[dict[str, Any]],
    state: dict[str, Any],
    now: float,
    rotation_seconds: int,
    history_size: int = DEFAULT_REPEAT_WINDOW,
    recency_boost: float = DEFAULT_RECENCY_BOOST,
    recency_decay_days: float = DEFAULT_RECENCY_DECAY_DAYS,
) -> tuple[dict[str, Any], str]:
    if not inventory:
        raise RuntimeError("no supported photos are available")
    by_id = {item["id"]: item for item in inventory}
    featured = state.get("featured") or {}
    featured_id = str(featured.get("id") or "")
    if featured_id in by_id and float(featured.get("until") or 0) > now:
        return by_id[featured_id], "new"

    slot = int(now // rotation_seconds)
    published_id = str(state.get("published_id") or "")
    if (
        published_id in by_id
        and state.get("published_mode") == "rotation"
        and int(state.get("published_slot") or -1) == slot
    ):
        return by_id[published_id], "rotation"

    history = state.get("display_history") or []
    recent_history = history[-history_size:] if history_size > 0 else []
    excluded = set(str(value) for value in recent_history)
    last_featured = str((state.get("last_featured") or {}).get("id") or featured_id)
    if last_featured:
        excluded.add(last_featured)
    candidates = [item for item in inventory if item["id"] not in excluded]
    if not candidates:
        candidates = inventory

    ranked: list[tuple[float, str, dict[str, Any]]] = []
    for item in candidates:
        age_days = effective_recency_age_days(item, state, now)
        weight = recency_weight(age_days, recency_boost, recency_decay_days)
        digest = hashlib.sha256(f"framefeed-recency-playlist:{slot}:{item['id']}".encode()).digest()
        integer = int.from_bytes(digest[:8], "big")
        uniform = (integer + 1) / (2**64 + 1)
        # An exponential race gives deterministic weighted sampling per hour.
        priority = -math.log(uniform) / weight
        ranked.append((priority, item["id"], item))
    chosen = min(ranked, key=lambda value: (value[0], value[1]))[2]
    return chosen, "rotation"


def effective_recency_age_days(item: dict[str, Any], state: dict[str, Any], now: float) -> float:
    seen = state.get("seen") or {}
    first_seen = float(seen.get(item["id"]) or 0)
    baseline_cutoff = float(
        state.get("recency_baseline_cutoff")
        or max((float(value) for value in seen.values()), default=0)
    )
    candidates: list[float] = []
    date_created = float(item.get("date_created") or 0)
    if date_created:
        candidates.append(max(0.0, (now - date_created) / 86400))
    # Initial-import photos use Apple's date. Later additions also use the
    # exact time this worker first observed them, including old photos added now.
    if first_seen and (first_seen > baseline_cutoff or not candidates):
        candidates.append(max(0.0, (now - first_seen) / 86400))
    return min(candidates) if candidates else 3650.0


def recency_weight(
    age_days: float,
    boost: float = DEFAULT_RECENCY_BOOST,
    decay_days: float = DEFAULT_RECENCY_DECAY_DAYS,
) -> float:
    return 1.0 + boost * math.exp(-max(0.0, age_days) / decay_days)


def orient_image(image: Image.Image, rotation_degrees: int) -> Image.Image:
    """Apply camera metadata, then rotate clockwise for the physical display."""
    oriented = ImageOps.exif_transpose(image)
    if rotation_degrees:
        oriented = oriented.rotate(-rotation_degrees, expand=True)
    return oriented.convert("RGB")


def analysis_version(config: Config) -> str:
    model = config.face_model if config.face_detector == "immich" else "yunet-2023mar"
    return (
        f"{config.face_detector}-{model}-v1"
        f":score={config.face_min_score:.3f}"
        f":margin={config.face_margin_ratio:.3f}"
        f":rotation={config.rotation_degrees}"
    )


def load_analysis_jsonl(path: Path, version: str) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(value, dict) or value.get("analysis_version") != version:
                    continue
                image_id = str(value.get("image_id") or "")
                if image_id:
                    records[image_id] = value
    except FileNotFoundError:
        pass
    return records


def append_analysis_jsonl(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(value, separators=(",", ":"), sort_keys=True))
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(path, 0o600)


def calculate_face_safe_crop(
    image_width: int,
    image_height: int,
    faces: list[dict[str, Any]],
    target_width: int,
    target_height: int,
    margin_ratio: float,
    min_retained_fraction: float = 0.0,
    min_face_retained_fraction: float | None = None,
) -> dict[str, Any]:
    """Return a normalized crop box, or a contain fallback for unsafe groups."""
    source_aspect = image_width / image_height
    target_aspect = target_width / target_height
    if source_aspect > target_aspect:
        crop_width = target_aspect / source_aspect
        crop_height = 1.0
    else:
        crop_width = 1.0
        crop_height = source_aspect / target_aspect

    retained_fraction = crop_width * crop_height
    retained_threshold = min_retained_fraction
    if faces and min_face_retained_fraction is not None:
        retained_threshold = min_face_retained_fraction
    if retained_fraction < retained_threshold:
        return {
            "mode": "contain-aspect-fallback",
            "box": [0.0, 0.0, 1.0, 1.0],
            "retained_fraction": retained_fraction,
        }

    if not faces:
        left = (1.0 - crop_width) / 2
        top = (1.0 - crop_height) / 2
        return {
            "mode": "cover-center",
            "box": [left, top, left + crop_width, top + crop_height],
        }

    expanded: list[tuple[float, float, float, float]] = []
    for face in faces:
        box = face.get("box")
        if not isinstance(box, list) or len(box) != 4:
            continue
        x1, y1, x2, y2 = (float(value) for value in box)
        face_width = max(0.0, x2 - x1)
        face_height = max(0.0, y2 - y1)
        if face_width <= 0 or face_height <= 0:
            continue
        x_margin = face_width * margin_ratio
        y_margin = face_height * margin_ratio
        expanded.append(
            (
                max(0.0, x1 - x_margin),
                max(0.0, y1 - y_margin),
                min(1.0, x2 + x_margin),
                min(1.0, y2 + y_margin),
            )
        )

    if not expanded:
        left = (1.0 - crop_width) / 2
        top = (1.0 - crop_height) / 2
        return {
            "mode": "cover-center",
            "box": [left, top, left + crop_width, top + crop_height],
        }

    safe_left = min(box[0] for box in expanded)
    safe_top = min(box[1] for box in expanded)
    safe_right = max(box[2] for box in expanded)
    safe_bottom = max(box[3] for box in expanded)
    if safe_right - safe_left > crop_width or safe_bottom - safe_top > crop_height:
        return {"mode": "contain-fallback", "box": [0.0, 0.0, 1.0, 1.0]}

    focus_x = (safe_left + safe_right) / 2
    focus_y = (safe_top + safe_bottom) / 2
    left = min(max(focus_x - crop_width / 2, 0.0), 1.0 - crop_width)
    # Faces generally compose better slightly above the vertical midpoint.
    top = min(max(focus_y - crop_height * 0.42, 0.0), 1.0 - crop_height)

    if left > safe_left:
        left = safe_left
    if left + crop_width < safe_right:
        left = safe_right - crop_width
    if top > safe_top:
        top = safe_top
    if top + crop_height < safe_bottom:
        top = safe_bottom - crop_height
    left = min(max(left, 0.0), 1.0 - crop_width)
    top = min(max(top, 0.0), 1.0 - crop_height)
    return {
        "mode": "cover-face-safe",
        "box": [left, top, left + crop_width, top + crop_height],
    }


def detect_faces_yunet(source: Path, config: Config) -> tuple[int, int, list[dict[str, Any]]]:
    """Detect faces locally with OpenCV YuNet and return normalized boxes."""
    if not config.face_model_path.is_file():
        raise RuntimeError(f"YuNet model is missing: {config.face_model_path}")

    with Image.open(source) as original:
        image = orient_image(original, config.rotation_degrees)
        image_width, image_height = image.size
        preview = image.copy()
    preview.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
    pixels = cv2.cvtColor(np.asarray(preview), cv2.COLOR_RGB2BGR)
    detector = cv2.FaceDetectorYN.create(
        str(config.face_model_path),
        "",
        preview.size,
        config.face_min_score,
        0.3,
        5000,
    )
    detector.setInputSize(preview.size)
    _, detections = detector.detect(pixels)
    faces: list[dict[str, Any]] = []
    if detections is not None:
        for detection in detections:
            x, y, width, height = (float(value) for value in detection[:4])
            score = float(detection[-1])
            normalized = [
                max(0.0, min(1.0, x / preview.width)),
                max(0.0, min(1.0, y / preview.height)),
                max(0.0, min(1.0, (x + width) / preview.width)),
                max(0.0, min(1.0, (y + height) / preview.height)),
            ]
            if normalized[2] > normalized[0] and normalized[3] > normalized[1]:
                faces.append({"box": normalized, "score": round(score, 6)})
    faces.sort(key=lambda face: tuple(face["box"]))
    return image_width, image_height, faces


def detect_faces_immich(source: Path, config: Config) -> tuple[int, int, list[dict[str, Any]]]:
    """Use an existing Immich machine-learning service as an optional detector."""
    if not config.face_analysis_url:
        raise RuntimeError("face analysis URL is not configured")

    with Image.open(source) as original:
        image = orient_image(original, config.rotation_degrees)
        image_width, image_height = image.size
        preview = image.copy()
    preview.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
    encoded = io.BytesIO()
    preview.save(encoded, format="JPEG", quality=88, optimize=True)

    entries = {
        "facial-recognition": {
            "detection": {
                "modelName": config.face_model,
                "options": {"minScore": config.face_min_score},
            },
            # Immich's recognition stage converts detector arrays to its stable,
            # serializable face response. Embeddings are discarded immediately.
            "recognition": {"modelName": config.face_model, "options": {}},
        }
    }
    response = requests.post(
        config.face_analysis_url,
        data={"entries": json.dumps(entries, separators=(",", ":"))},
        files={"image": ("analysis.jpg", encoded.getvalue(), "image/jpeg")},
        timeout=(5, 120),
        headers={"User-Agent": USER_AGENT},
    )
    response.raise_for_status()
    payload = response.json()
    response_width = int(payload.get("imageWidth") or preview.width)
    response_height = int(payload.get("imageHeight") or preview.height)
    raw_faces = payload.get("facial-recognition") or []
    faces: list[dict[str, Any]] = []
    if isinstance(raw_faces, list):
        for raw_face in raw_faces:
            if not isinstance(raw_face, dict):
                continue
            box = raw_face.get("boundingBox") or {}
            try:
                normalized = [
                    max(0.0, min(1.0, float(box["x1"]) / response_width)),
                    max(0.0, min(1.0, float(box["y1"]) / response_height)),
                    max(0.0, min(1.0, float(box["x2"]) / response_width)),
                    max(0.0, min(1.0, float(box["y2"]) / response_height)),
                ]
                score = float(raw_face.get("score") or 0)
            except (KeyError, TypeError, ValueError, ZeroDivisionError):
                continue
            if normalized[2] > normalized[0] and normalized[3] > normalized[1]:
                faces.append({"box": normalized, "score": round(score, 6)})
    faces.sort(key=lambda face: tuple(face["box"]))
    return image_width, image_height, faces


def detect_faces(source: Path, config: Config) -> tuple[int, int, list[dict[str, Any]]]:
    if config.face_detector == "yunet":
        return detect_faces_yunet(source, config)
    if config.face_detector == "immich":
        return detect_faces_immich(source, config)
    raise RuntimeError("face detection is disabled")


def analyze_photo(item: dict[str, Any], config: Config) -> dict[str, Any]:
    width, height, faces = detect_faces(item["path"], config)
    if config.advanced_crop:
        crop = crop_v2.calculate_subject_zoom_crop(
            width,
            height,
            faces,
            config.width,
            config.height,
        )
    else:
        crop = calculate_face_safe_crop(
            width,
            height,
            faces,
            config.width,
            config.height,
            config.face_margin_ratio,
            config.min_crop_retained_fraction,
            config.min_face_retained_fraction,
        )
    face_count = len(faces)
    return {
        "analysis_version": analysis_version(config),
        "image_id": item["id"],
        "relative": item["relative"],
        "analyzed_at": datetime.now(UTC).isoformat(),
        "width": width,
        "height": height,
        "faces": faces,
        "crop": crop,
        "description": (
            f"{face_count} face{'s' if face_count != 1 else ''} detected; layout {crop['mode']}"
        ),
    }


def analysis_for_layout(analysis: dict[str, Any], config: Config) -> dict[str, Any]:
    """Recompute only layout geometry while reusing cached face detection."""
    adjusted = dict(analysis)
    faces = analysis.get("faces") or []
    crop = calculate_face_safe_crop(
        int(analysis["width"]),
        int(analysis["height"]),
        faces,
        config.width,
        config.height,
        config.face_margin_ratio,
        config.min_crop_retained_fraction,
        config.min_face_retained_fraction,
    )
    adjusted["crop"] = crop
    face_count = len(faces)
    adjusted["description"] = (
        f"{face_count} face{'s' if face_count != 1 else ''} detected; layout {crop['mode']}"
    )
    return adjusted


def contain_with_blur(image: Image.Image, config: Config) -> Image.Image:
    background = ImageOps.fit(
        image,
        (config.width, config.height),
        method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.5),
    ).filter(ImageFilter.GaussianBlur(config.blur_radius))
    background = Image.blend(background, Image.new("RGB", background.size, "black"), 0.18)
    foreground = ImageOps.contain(
        image, (config.width, config.height), method=Image.Resampling.LANCZOS
    )
    left = (config.width - foreground.width) // 2
    top = (config.height - foreground.height) // 2
    background.paste(foreground, (left, top))
    return background


def render_contained_blur(source: Path, target: Path, config: Config) -> None:
    with Image.open(source) as original:
        image = orient_image(original, config.rotation_degrees)
    save_rendered_photo(contain_with_blur(image, config), target, config.jpeg_quality)


def crop_after_matte(
    image: Image.Image, visible: tuple[int, int, int, int], config: Config, analysis: dict | None
) -> dict[str, Any]:
    left, top, right, bottom = visible
    width, height = right - left, bottom - top
    faces = []
    for face in (analysis or {}).get("faces", []):
        box = face.get("box")
        if not isinstance(box, list) or len(box) != 4:
            continue
        ratios = [
            (box[0] * image.width - left) / width,
            (box[1] * image.height - top) / height,
            (box[2] * image.width - left) / width,
            (box[3] * image.height - top) / height,
        ]
        faces.append({**face, "box": [min(1.0, max(0.0, value)) for value in ratios]})
    minimum = config.min_crop_retained_fraction if analysis is not None else 0.9
    return calculate_face_safe_crop(
        width,
        height,
        faces,
        config.width,
        config.height,
        config.face_margin_ratio,
        minimum,
        config.min_face_retained_fraction,
    )


def render_analyzed_photo(
    source: Path,
    target: Path,
    config: Config,
    analysis: dict[str, Any] | None,
    *,
    trim_matte: bool = False,
    saved_crop: dict[str, float] | None = None,
) -> str:
    crop = (analysis or {}).get("crop") or {}
    trimmed = False
    with Image.open(source) as original:
        image = orient_image(original, config.rotation_degrees)
    if saved_crop is not None:
        output = manual_crop(
            image,
            config.width / config.height,
            saved_crop,
            (config.width, config.height),
        )
        save_rendered_photo(output, target, config.jpeg_quality)
        return "manual-crop"
    if trim_matte:
        visible = white_matte_box(image)
        if visible != (0, 0, *image.size):
            crop = crop_after_matte(image, visible, config, analysis)
            image = image.crop(visible)
            trimmed = True

    crop_mode = str(crop.get("mode") or "contain-unanalysed")
    box = crop.get("box")
    if crop_mode in {"cover-face-safe", "cover-center"} and isinstance(box, list):
        width, height = image.size
        left, top, right, bottom = (float(value) for value in box)
        pixel_box = (
            max(0, min(width - 1, round(left * width))),
            max(0, min(height - 1, round(top * height))),
            max(1, min(width, round(right * width))),
            max(1, min(height, round(bottom * height))),
        )
        output = image.crop(pixel_box).resize(
            (config.width, config.height), Image.Resampling.LANCZOS
        )
    else:
        output = contain_with_blur(image, config)

    save_rendered_photo(output, target, config.jpeg_quality)
    return f"{crop_mode}-matte-trimmed" if trimmed else crop_mode


def save_rendered_photo(output: Image.Image, target: Path, quality: int) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".jpg", delete=False) as handle:
        temporary = Path(handle.name)
    try:
        output.save(
            temporary,
            format="JPEG",
            quality=quality,
            optimize=True,
            progressive=False,
            subsampling=0,
        )
        os.chmod(temporary, 0o644)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def frame_html(frame_filename: str, width: int, height: int) -> str:
    safe_name = html.escape(frame_filename, quote=True)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
  <meta name="robots" content="noindex,nofollow,noarchive,nosnippet,noimageindex">
  <meta http-equiv="Cache-Control" content="no-store, no-cache, must-revalidate, max-age=0">
  <title>FrameFeed</title>
  <style>
    html,body{{margin:0;width:100%;height:100%;overflow:hidden;background:#000}}
    body{{display:grid;place-items:center}}
    img{{display:block;width:100vw;height:100vh;object-fit:contain}}
    @page{{size:{width}px {height}px;margin:0}}
  </style>
</head>
<body><img src="frames/{safe_name}" width="{width}" height="{height}" alt=""></body>
</html>
"""


@dataclass(frozen=True)
class _PhotoSource:
    photo_dir: Path
    manifest_path: Path
    album_url: str | None = None
    managed: bool = False
    key: str = "legacy"

    def status(self) -> dict[str, Any]:
        return {
            "mode": "icloud" if self.album_url else "local",
            "configured": True,
            "managed": self.managed,
        }


class Worker:
    def __init__(self, config: Config, clock=utc_now):
        self.base_config = config
        self.config = config
        self.clock = clock
        self.stop_requested = False
        self.state_path = config.state_dir / "state.json"
        self.health_path = config.state_dir / "health.json"
        self.album_manifest_path = config.state_dir / "icloud-shared-manifest.json"
        self.source_path = config.state_dir / "photo-source.json"
        self.analysis_path = config.state_dir / "image-analysis.jsonl"
        self.overrides_path = config.state_dir / "config-overrides.json"
        self.access_policy_path = config.state_dir / "access-policy.json"
        self.base_access_policy = AccessPolicy.from_environment()
        self.overrides = load_overrides(self.overrides_path)
        self.config = config_with_overrides(self.base_config, self.overrides)
        self.analysis_version = analysis_version(self.config)
        self.analysis_cache = load_analysis_jsonl(self.analysis_path, self.analysis_version)
        self.diptych_picker = DiptychPicker.from_environment(config.state_dir)
        self._capture_dates: dict[tuple[str, float], float | None] = {}
        self.state = load_json(self.state_path, {})
        self.secret = read_secret(config.frame_secret_file)
        self.public_dir = config.site_root / self.secret
        self._last_batch_run: float = 0.0
        self._cycle_lock = threading.RLock()
        self._pending = threading.Condition(threading.RLock())
        self._run_requested = False
        self._force_sync = False
        self._restore_public_pages()

    def _source(self) -> _PhotoSource:
        settings = load_json(self.source_path, {})
        if settings.get("mode") == "local":
            return _PhotoSource(
                self.config.photo_dir, self.album_manifest_path, managed=True, key="local"
            )
        album_url = settings.get("album_url")
        if settings.get("mode") == "icloud" and isinstance(album_url, str):
            album_id = parse_shared_album_id(album_url)
            key = hashlib.sha256(album_id.encode()).hexdigest()
            directory = self.config.state_dir / "albums" / key
            return _PhotoSource(
                directory / "photos", directory / "manifest.json", album_url, True, key
            )
        return _PhotoSource(
            self.config.photo_dir,
            self.album_manifest_path,
            read_optional_secret(self.config.album_url_file),
        )

    def source_status(self) -> dict[str, Any]:
        return self._source().status()

    def access_policy_overrides(self) -> dict[str, Any]:
        raw = load_json(self.access_policy_path, {})
        allowed_keys = {"allow_ips", "deny_ips", "allow_countries", "deny_countries"}
        return {k: v for k, v in raw.items() if k in allowed_keys}

    def access_policy(self) -> AccessPolicy:
        overrides = self.access_policy_overrides()
        if not overrides:
            return self.base_access_policy
        try:
            return self.base_access_policy.with_overrides(overrides)
        except ValueError:
            LOG.warning("Ignoring invalid saved access policy overrides")
            return self.base_access_policy

    def update_access_policy(
        self,
        patch: dict[str, Any],
        *,
        peer_ip: str,
        headers: dict[str, str],
    ) -> dict[str, Any]:
        allowed_keys = {"allow_ips", "deny_ips", "allow_countries", "deny_countries"}
        unknown = set(patch) - allowed_keys
        if unknown:
            raise ValueError(f"unknown access policy keys: {', '.join(sorted(unknown))}")
        with self._pending:
            updated = self.access_policy_overrides()
            for key, value in patch.items():
                if value is None:
                    updated.pop(key, None)
                else:
                    updated[key] = value
            candidate = self.base_access_policy.with_overrides(updated)
            decision = candidate.evaluate(peer_ip, headers)
            if not decision.allowed:
                raise ValueError(
                    "This access policy would block your current connection "
                    f"({decision.client_ip or 'unknown IP'}). Add your IP or country first."
                )
            normalized: dict[str, Any] = {}
            candidate_dict = candidate.to_dict()
            for key in updated:
                normalized[key] = candidate_dict[key]
            atomic_json(self.access_policy_path, normalized)
            return candidate_dict

    def set_source(self, body: dict[str, Any]) -> dict[str, Any]:
        mode = body.get("mode")
        if mode not in ("local", "icloud") or body.keys() - {"mode", "album_url"}:
            raise ValueError("source must be local or icloud with an optional album_url")
        with self._pending:
            settings = {"mode": mode}
            if mode == "icloud":
                if "album_url" not in body:
                    current = self._source()
                    if current.album_url:
                        return current.status()
                    raise ValueError("an iCloud Shared Album URL is required")
                url = body["album_url"]
                if not isinstance(url, str) or len(url) > 2048:
                    raise ValueError("expected an iCloud Shared Album URL")
                album_id = parse_shared_album_id(url)
                settings["album_url"] = f"https://www.icloud.com/sharedalbum/#{album_id}"
            if settings != load_json(self.source_path, {}):
                atomic_json(self.source_path, settings)
                self.request_run(force_sync=mode == "icloud")
            return self.source_status()

    def _restore_public_pages(self) -> None:
        relative_frame = str(self.state.get("published_frame") or "")
        if not PUBLISHED_FRAME_RE.fullmatch(relative_frame):
            return
        frame_path = self.public_dir / relative_frame
        try:
            with Image.open(frame_path) as image:
                width, height = image.size
        except OSError:
            return
        self._publish_pages(frame_path.name, width, height)

    def _publish_pages(self, filename: str, width: int, height: int) -> None:
        manifest = {
            "revision": Path(filename).stem.removeprefix("frame-"),
            "image": f"frames/{filename}",
            "width": width,
            "height": height,
            "kiosk_version": KIOSK_VERSION,
        }
        pages = (
            ("index.html", frame_html(filename, width, height)),
            ("kiosk.html", kiosk_html(filename, width, height)),
            ("current.json", json.dumps(manifest, separators=(",", ":")) + "\n"),
        )
        for name, content in pages:
            path = self.public_dir / name
            try:
                unchanged = path.stat().st_mode & 0o777 == 0o644 and (
                    path.read_bytes() == content.encode("utf-8")
                )
            except FileNotFoundError:
                unchanged = False
            if not unchanged:
                atomic_text(path, content)

    def reload_overrides(self) -> None:
        fresh = load_overrides(self.overrides_path)
        if fresh != self.overrides:
            config = config_with_overrides(self.base_config, fresh)
            self.overrides = fresh
            self.config = config
            new_version = analysis_version(self.config)
            if new_version != self.analysis_version:
                self.analysis_version = new_version
                self.analysis_cache = load_analysis_jsonl(self.analysis_path, self.analysis_version)
            LOG.info("Reloaded configuration overrides")

    def set_overrides(self, overrides: dict[str, Any]) -> None:
        cleaned: dict[str, Any] = {}
        for key, value in overrides.items():
            if key not in OVERRIDEABLE_KEYS:
                continue
            cleaned[key] = coerce_override(key, value, self.base_config)
        with self._cycle_lock, self._pending:
            save_overrides(self.overrides_path, cleaned)
            self.reload_overrides()

    def override_settings(self) -> dict[str, Any]:
        overrides = load_overrides(self.overrides_path)
        return {
            "values": config_public(config_with_overrides(self.base_config, overrides)),
            "overrides": overrides,
            "base": config_public(self.base_config),
        }

    def update_overrides(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._pending:
            previous = load_overrides(self.overrides_path)
            updated = previous.copy()
            try:
                for key, value in patch.items():
                    if key not in OVERRIDEABLE_KEYS:
                        raise ValueError(f"unknown config key: {key}")
                    if value is None:
                        updated.pop(key, None)
                    else:
                        updated[key] = coerce_override(key, value, self.base_config)
                config = config_with_overrides(self.base_config, updated)
                config.validate()
            except (OverflowError, RuntimeError) as exc:
                raise ValueError(str(exc)) from exc
            if updated != previous:
                save_overrides(self.overrides_path, updated)
                self.request_run()
            return config_public(config)

    def analysis_for(self, item: dict[str, Any]) -> dict[str, Any] | None:
        cached = self.analysis_cache.get(item["id"])
        if cached is not None:
            return analysis_for_layout(cached, self.config)
        if self.config.face_detector == "none":
            return None
        try:
            value = analyze_photo(item, self.config)
        except Exception as exc:
            LOG.warning(
                "Face analysis unavailable for one photo; using uncropped fallback: %s",
                type(exc).__name__,
            )
            return None
        append_analysis_jsonl(self.analysis_path, value)
        self.analysis_cache[item["id"]] = value
        LOG.info(
            "Cached face-safe crop metadata for one photo (%d faces, %s)",
            len(value["faces"]),
            value["crop"]["mode"],
        )
        return analysis_for_layout(value, self.config)

    def analyze_pending(self, inventory: list[dict[str, Any]], exclude_id: str = "") -> None:
        remaining = self.config.analysis_batch_size
        if remaining <= 0 or self.config.face_detector == "none":
            return
        now = self.clock()
        if self.config.batch_mode == "scheduled":
            from datetime import datetime as _dt

            local_hour = _dt.fromtimestamp(now).hour
            hours_since_last = (now - self._last_batch_run) / 3600
            interval_hours = self.config.batch_interval_seconds / 3600
            if local_hour != self.config.batch_hour or hours_since_last < interval_hours:
                return
            self._last_batch_run = now
            remaining = max(remaining, len(inventory))
        for item in sorted(inventory, key=lambda candidate: candidate["id"]):
            if remaining <= 0:
                break
            if item["id"] == exclude_id or item["id"] in self.analysis_cache:
                continue
            before = len(self.analysis_cache)
            self.analysis_for(item)
            if len(self.analysis_cache) == before:
                # Avoid hammering a detector that is currently unavailable.
                break
            remaining -= 1

    def request_stop(self, *_: Any) -> None:
        with self._pending:
            self.stop_requested = True
            self._pending.notify()

    def request_run(self, force_sync: bool = False) -> None:
        with self._pending:
            self._run_requested = True
            self._force_sync |= force_sync
            self._pending.notify()

    def sync_if_due(
        self, now: float, force: bool = False, *, source: _PhotoSource | None = None
    ) -> None:
        source = source or self._source()
        if source.key != self.state.get("last_album_sync_source", "legacy"):
            self.state["last_album_sync_source"] = source.key
            self.state.pop("last_album_sync", None)
            self.state.pop("last_album_sync_result", None)
        if not source.album_url:
            return
        last_sync = float(self.state.get("last_album_sync") or 0)
        if not force and now - last_sync < self.config.album_sync_interval_seconds:
            return
        result = sync_shared_album(
            source.album_url,
            source.photo_dir,
            source.manifest_path,
        )
        self.state["last_album_sync"] = now
        self.state["last_album_sync_result"] = result
        LOG.info(
            "Shared Album sync complete: %d active, %d new",
            result["assets"],
            result["downloaded"],
        )

    def publish(self, now: float) -> dict[str, Any]:
        with self._cycle_lock:
            with self._pending:
                self.reload_overrides()
                source = self._source()
            return self._publish(now, source)

    def _publish(
        self, now: float, source: _PhotoSource, sync_error: Exception | None = None
    ) -> dict[str, Any]:
        namespace = source.key if source.managed and source.album_url else ""
        inventory = image_inventory(source.photo_dir, namespace)
        if source.managed and not source.album_url:
            assets = load_json(self.album_manifest_path, {}).get("assets") or {}
            if isinstance(assets, dict):
                mirrored = {
                    str(asset.get("filename") or "")
                    for asset in assets.values()
                    if isinstance(asset, dict)
                }
                inventory = [item for item in inventory if item["relative"] not in mirrored]
        else:
            add_shared_album_dates(inventory, source.manifest_path)
        add_exif_capture_dates(inventory, self._capture_dates)
        update_inventory_state(self.state, inventory, now, self.config.new_photo_hold_seconds)
        if not float(self.state.get("recency_baseline_cutoff") or 0):
            self.state["recency_baseline_cutoff"] = max(
                (float(value) for value in (self.state.get("seen") or {}).values()),
                default=now,
            )
        history = self.state.setdefault("display_history", [])
        previously_published = str(self.state.get("published_id") or "")
        if previously_published and not history:
            history.append(previously_published)
        chosen, mode = choose_photo(
            inventory,
            self.state,
            now,
            self.config.rotation_seconds,
            history_size=self.config.repeat_window,
            recency_boost=self.config.recency_boost,
            recency_decay_days=self.config.recency_decay_days,
        )
        slot = int(now // self.config.rotation_seconds)
        partner = None
        then_and_now = None
        can_pair = (
            self.config.width > self.config.height and pairing_allowed(self.state, slot, mode)
        )
        if self.diptych_picker and can_pair and self.config.then_and_now_enabled:
            then_and_now = choose_then_and_now(
                self.diptych_picker,
                inventory,
                self.state,
                self.analysis_cache,
                rotation=self.config.rotation_degrees,
                now=now,
                slot=slot,
                mode=mode,
                repeat_window=self.config.repeat_window,
            )
            if then_and_now is not None:
                chosen, partner = then_and_now
        analysis = self.analysis_for(chosen)
        if then_and_now is None and self.diptych_picker and can_pair:
            partner = self.diptych_picker.choose(
                chosen,
                inventory,
                self.state,
                self.analysis_cache,
                rotation=self.config.rotation_degrees,
                now=now,
                mode=mode,
                repeat_window=self.config.repeat_window,
            )
        crops = saved_crops(self.config.state_dir)
        primary_crop = crops.get(chosen["id"])
        partner_crop = crops.get(partner["id"]) if partner else None
        render = {
            "version": (analysis or {}).get("analysis_version"),
            "crop": (analysis or {}).get("crop"),
            "frame": [self.config.width, self.config.height],
            "rotation": self.config.rotation_degrees,
        }
        # Preserve revisions produced before default JPEG and blur settings were tracked.
        if self.config.jpeg_quality != DEFAULT_JPEG_QUALITY:
            render["jpeg_quality"] = self.config.jpeg_quality
        if self.config.blur_radius != DEFAULT_BLUR_RADIUS:
            render["blur_radius"] = self.config.blur_radius
        if self.config.trim_white_matte:
            render["trim_white_matte"] = True
        age_labels: tuple[str, str] = ("", "")
        if partner:
            render["diptych"] = [PAIRING_VERSION, partner["id"], partner["mtime"]]
            picker = self.diptych_picker
            if picker is not None and picker.birth is not None and self.config.diptych_age_captions:
                today = datetime.fromtimestamp(now, UTC).date()
                first = picker.details(chosen, self.config.rotation_degrees)
                second = picker.details(partner, self.config.rotation_degrees)
                age_labels = (
                    age_caption(first.taken if first else None, picker.birth, today),
                    age_caption(second.taken if second else None, picker.birth, today),
                )
                if any(age_labels):
                    render["age_captions"] = [CAPTION_VERSION, *age_labels]
        if then_and_now is not None:
            render["then_and_now"] = True
        if primary_crop is not None or partner_crop is not None:
            render["saved_crops"] = [primary_crop, partner_crop]
        analysis_signature = hashlib.sha256(
            json.dumps(render, sort_keys=True).encode()
        ).hexdigest()[:16]

        previous_id = str(self.state.get("published_id") or "")
        previous_mode = str(self.state.get("published_mode") or "")
        previous_analysis = str(self.state.get("published_analysis") or "")
        relative_frame = str(self.state.get("published_frame") or "")
        current_frame = self.public_dir / relative_frame
        needs_render = (
            chosen["id"] != previous_id
            or mode != previous_mode
            or analysis_signature != previous_analysis
            or not PUBLISHED_FRAME_RE.fullmatch(relative_frame)
            or not current_frame.is_file()
        )
        filename = current_frame.name
        if needs_render:
            revision = hashlib.sha256(
                f"{chosen['id']}:{mode}:{analysis_signature}:{int(now)}".encode()
            ).hexdigest()[:16]
            filename = f"frame-{revision}.jpg"
            frame_path = self.public_dir / "frames" / filename
            if partner:
                layout = render_diptych(
                    chosen["path"],
                    partner["path"],
                    frame_path,
                    self.config.width,
                    self.config.height,
                    self.config.rotation_degrees,
                    self.config.jpeg_quality,
                    trim_matte=self.config.trim_white_matte,
                    saved_crops=(primary_crop, partner_crop),
                    age_labels=age_labels,
                )
            else:
                layout = render_analyzed_photo(
                    chosen["path"],
                    frame_path,
                    self.config,
                    analysis,
                    trim_matte=self.config.trim_white_matte,
                    saved_crop=primary_crop,
                )
        self._publish_pages(filename, self.config.width, self.config.height)

        if needs_render:
            self.state["published_id"] = chosen["id"]
            self.state["published_mode"] = mode
            self.state["published_frame"] = f"frames/{filename}"
            self.state["published_at"] = now
            self.state["published_slot"] = slot
            self.state["published_analysis"] = analysis_signature
            self.state["published_layout"] = layout
            record_diptych(
                self.state, chosen["id"], partner["id"] if partner else None,
                mode, self.config.repeat_window,
            )
            if then_and_now is not None:
                record_then_and_now(self.state, then_and_now, slot)
            if chosen["id"] != previous_id:
                history.append(chosen["id"])
                self.state["display_history"] = history[-MAX_REPEAT_WINDOW:]
            if mode == "new":
                self.state["last_featured"] = {"id": chosen["id"], "at": now}
            self._prune_public_frames(keep=6)
            self._prune_stale_public_paths()
            LOG.info(
                "Published a %s photo using %s (%d photos available)",
                mode,
                layout,
                len(inventory),
            )

        record_rotation_layout(self.state, slot, mode)
        self.state["last_success"] = now
        self.state["photo_count"] = len(inventory)
        atomic_json(self.state_path, self.state)
        health = {
            "heartbeat": now,
            "last_success": now,
            "photo_count": len(inventory),
            "status": "degraded" if sync_error else "ok",
        }
        if sync_error:
            health.update({"last_error_at": now, "last_error": type(sync_error).__name__})
        atomic_json(self.health_path, health)
        self.analyze_pending(inventory, exclude_id=chosen["id"])
        return health

    def _prune_public_frames(self, keep: int) -> None:
        frames = self.public_dir / "frames"
        if not frames.exists():
            return
        candidates = sorted(
            (path for path in frames.glob("frame-*.jpg") if path.is_file()),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        for stale in candidates[keep:]:
            stale.unlink(missing_ok=True)

    def _prune_stale_public_paths(self) -> None:
        """Remove generated output left behind after a frame-secret rotation."""
        if not self.config.site_root.exists():
            return
        for candidate in self.config.site_root.iterdir():
            if candidate == self.public_dir or not candidate.is_dir():
                continue
            if SECRET_RE.fullmatch(candidate.name) and (candidate / "index.html").is_file():
                shutil.rmtree(candidate)

    def heartbeat_error(self, now: float, error: Exception) -> None:
        health = load_json(self.health_path, {})
        health.update(
            {
                "heartbeat": now,
                "last_error_at": now,
                "last_error": type(error).__name__,
                "status": "degraded",
            }
        )
        atomic_json(self.health_path, health)

    def run_once(self, force_sync: bool = False) -> dict[str, Any]:
        with self._cycle_lock:
            with self._pending:
                self.reload_overrides()
                source = self._source()
            now = self.clock()
            sync_error = None
            try:
                self.sync_if_due(now, force=force_sync, source=source)
            except Exception as exc:
                sync_error = exc
                LOG.warning(
                    "Shared Album sync failed (%s); using available photos", type(exc).__name__
                )
            return self._publish(now, source, sync_error)

    def run_forever(self) -> None:
        signal.signal(signal.SIGTERM, self.request_stop)
        signal.signal(signal.SIGINT, self.request_stop)
        while not self.stop_requested:
            with self._pending:
                force_sync = self._force_sync
                self._force_sync = False
                self._run_requested = False
            started = self.clock()
            try:
                self.run_once(force_sync=force_sync)
            except Exception as exc:  # Keep last good image during upstream outages.
                LOG.exception("Frame update failed; preserving the last published image")
                self.heartbeat_error(started, exc)
            elapsed = max(0, self.clock() - started)
            remaining = max(1, self.config.scan_interval_seconds - elapsed)
            with self._pending:
                self._pending.wait_for(
                    lambda: self._run_requested or self.stop_requested, timeout=remaining
                )


def healthcheck(config: Config) -> int:
    overrides = load_overrides(config.state_dir / "config-overrides.json")
    config = config_with_overrides(config, overrides)
    health = load_json(config.state_dir / "health.json", {})
    heartbeat = float(health.get("heartbeat") or 0)
    maximum_age = max(config.scan_interval_seconds * 3, 900)
    if utc_now() - heartbeat > maximum_age:
        print("frame worker heartbeat is stale", file=sys.stderr)
        return 1
    if not float(health.get("last_success") or 0):
        print("frame worker has never published successfully", file=sys.stderr)
        return 1
    return 0


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--force-sync", action="store_true")
    parser.add_argument("--healthcheck", action="store_true")
    parser.add_argument("--render-nginx-access", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    config = Config.from_environment()
    if args.render_nginx_access:
        base_policy = AccessPolicy.from_environment()
        saved = load_json(config.state_dir / "access-policy.json", {})
        allowed_keys = {"allow_ips", "deny_ips", "allow_countries", "deny_countries"}
        overrides = {k: v for k, v in saved.items() if k in allowed_keys}
        policy = base_policy.with_overrides(overrides) if overrides else base_policy
        sys.stdout.write(render_nginx_access_conf(policy))
        return 0
    config.validate()
    if args.healthcheck:
        return healthcheck(config)
    worker = Worker(config)
    from framefeed.admin_server import start_admin_server

    start_admin_server(worker)
    if args.once:
        worker.run_once(force_sync=args.force_sync)
    else:
        worker.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
