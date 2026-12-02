"""Handlers for the admin crop editor and kiosk viewer check-ins."""

from __future__ import annotations

import io
import re
import secrets
import threading
import time
from typing import Any

from PIL import Image

from .app import image_inventory, orient_image
from .frameops import (
    CHECKIN_FILE,
    CROPS_FILE,
    FRAME_REVISION,
    PHOTO_ID,
    expected_revision,
    normalize_crop,
    read_object,
    saved_crops,
    write_object,
)

_writes = threading.Lock()
_webview = re.compile(r"\bwv\b", re.IGNORECASE)


def _inventory(worker) -> dict[str, Any]:
    source = worker._source()
    namespace = source.key if source.managed and source.album_url else ""
    return {item["id"]: item for item in image_inventory(source.photo_dir, namespace)}


def crop_targets(worker) -> dict[str, Any]:
    state = read_object(worker.state_path)
    photo_id = state.get("published_id")
    companion = (state.get("diptych") or {}).get("partner")
    paired = state.get("published_layout") == "diptych"
    candidates = [(photo_id, "Left photo" if paired else "Current photo")]
    if paired:
        candidates.append((companion, "Right photo"))
    inventory = _inventory(worker)
    crops = saved_crops(worker.config.state_dir)
    return {
        "width": worker.config.width,
        "height": worker.config.height,
        "paired": paired,
        "photos": [
            {"id": key, "label": label, "saved": crops.get(key)}
            for key, label in candidates
            if key in inventory
        ],
    }


def _find_photo(worker, key: str):
    if not PHOTO_ID.fullmatch(key):
        return None
    item = _inventory(worker).get(key)
    if item and item["path"].resolve().is_relative_to(worker._source().photo_dir.resolve()):
        return item["path"]
    return None


def serve_crop_image(handler, key: str) -> None:
    path = _find_photo(handler.worker, key)
    if path is None:
        handler._send_error_json("Photo is unavailable", 404)
        return
    try:
        with Image.open(path) as original:
            original.draft("RGB", (1440, 1440))
            image = orient_image(original, handler.worker.config.rotation_degrees)
        image.thumbnail((1440, 1440), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        image.save(output, "JPEG", quality=86)
    except (OSError, ValueError, Image.DecompressionBombError):
        handler._send_error_json("Photo could not be opened", 422)
        return
    payload = output.getvalue()
    handler.send_response(200)
    handler._send_private_headers()
    handler.send_header("Content-Type", "image/jpeg")
    handler.send_header("Content-Length", str(len(payload)))
    handler.end_headers()
    handler.wfile.write(payload)


def save_crop(handler) -> None:
    if handler.headers.get_content_type() != "application/json":
        handler._send_error_json("expected application/json", 415)
        return
    try:
        body = handler._read_json_body()
        if not isinstance(body, dict) or body.keys() != {"id", "crop"}:
            raise ValueError("Send a photo ID and crop.")
        key = body["id"]
        if not isinstance(key, str) or not PHOTO_ID.fullmatch(key):
            raise ValueError("Invalid photo ID.")
        crop = normalize_crop(body["crop"]) if body["crop"] is not None else None
    except (ValueError, TypeError) as exc:
        handler._send_error_json(str(exc), 400)
        return
    worker = handler.worker
    if _find_photo(worker, key) is None:
        handler._send_error_json("Photo is unavailable", 404)
        return
    with _writes:
        crops = saved_crops(worker.config.state_dir)
        if crop is None:
            crops.pop(key, None)
        else:
            crops[key] = crop
        write_object(worker.config.state_dir / CROPS_FILE, crops)
    worker.request_run()
    handler._send_json({"ok": True, "saved": crop})


def display_checkin(handler) -> None:
    worker = handler.worker
    supplied = handler.headers.get("X-Frame-Key", "").encode()
    ua = handler.headers.get("User-Agent", "")
    if not (
        secrets.compare_digest(supplied, worker.secret.encode())
        and "Android" in ua
        and _webview.search(ua)
    ):
        handler._send_error_json("not found", 404)
        return
    if handler.headers.get_content_type() != "application/json":
        handler._send_error_json("expected application/json", 415)
        return
    try:
        body = handler._read_json_body()
        revision = body.get("revision") if isinstance(body, dict) else None
        if not isinstance(revision, str) or not FRAME_REVISION.fullmatch(revision):
            raise ValueError("invalid revision")
    except (ValueError, TypeError):
        handler._send_error_json("invalid revision", 400)
        return
    dest = worker.config.state_dir / CHECKIN_FILE
    now = time.time()
    state = read_object(worker.state_path)
    with _writes:
        prior = read_object(dest)
        accepted = {prior.get("revision"), expected_revision(state)}
        frame_file = worker.public_dir / f"frames/frame-{revision}.jpg"
        if revision not in accepted and not frame_file.is_file():
            handler._send_error_json("unknown revision", 409)
            return
        if revision != prior.get("revision") or now - float(prior.get("checked_at") or 0) > 10:
            write_object(dest, {"revision": revision, "checked_at": now})
    handler._send_json({"ok": True})
