"""Saved manual crops and a display's last decoded-slide acknowledgement."""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image

CROPS_FILE = "manual-crops.json"
CHECKIN_FILE = "display-checkin.json"
PHOTO_ID = re.compile(r"[0-9a-f]{64}")
FRAME_REVISION = re.compile(r"[0-9a-f]{16}")
FRAME_PATH = re.compile(r"frames/frame-([0-9a-f]{16})\.jpg")


def read_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def write_object(path: Path, value: dict[str, Any]) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(value, file, separators=(",", ":"), allow_nan=False)
            file.write("\n")
            file.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def normalize_crop(value: Any) -> dict[str, float]:
    if not isinstance(value, dict) or value.keys() != {"x", "y", "zoom"}:
        raise ValueError("Send a horizontal position, vertical position, and zoom.")
    if any(type(number) not in (int, float) for number in value.values()):
        raise ValueError("Crop values must be finite numbers.")
    x, y, zoom = (value[key] for key in ("x", "y", "zoom"))
    if not (0 <= x <= 1 and 0 <= y <= 1 and 1 <= zoom <= 3):
        raise ValueError("Crop position must be between 0 and 1 and zoom between 1× and 3×.")
    return {"x": round(x, 4), "y": round(y, 4), "zoom": round(zoom, 4)}


def saved_crops(state_dir: Path) -> dict[str, dict[str, float]]:
    crops = {}
    for photo_id, crop in read_object(state_dir / CROPS_FILE).items():
        if PHOTO_ID.fullmatch(photo_id):
            try:
                crops[photo_id] = normalize_crop(crop)
            except ValueError:
                continue
    return crops


def crop_box(width: int, height: int, aspect: float, crop: dict[str, float]) -> tuple[float, ...]:
    crop_width = min(width, height * aspect) / crop["zoom"]
    crop_height = crop_width / aspect
    left = min(max(crop["x"] * width - crop_width / 2, 0), width - crop_width)
    top = min(max(crop["y"] * height - crop_height / 2, 0), height - crop_height)
    return left, top, left + crop_width, top + crop_height


def manual_crop(
    image: Image.Image, aspect: float, crop: dict[str, float], size: tuple[int, int]
) -> Image.Image:
    return image.resize(size, Image.Resampling.LANCZOS, box=crop_box(*image.size, aspect, crop))


def expected_revision(state: dict[str, Any]) -> str | None:
    match = FRAME_PATH.fullmatch(str(state.get("published_frame") or ""))
    return match.group(1) if match else None


def display_health(state_dir: Path, state: dict[str, Any], now: float) -> dict[str, Any]:
    checkin = read_object(state_dir / CHECKIN_FILE)
    received = checkin.get("checked_at")
    painted = checkin.get("revision")
    expected = expected_revision(state)
    updated = state.get("published_at") or 0
    if not isinstance(received, (int, float)):
        status = "waiting_for_first_checkin"
        received = None
    elif now - received > 125:
        status = "no_recent_checkin"
    elif expected is not None and painted == expected:
        status = "current"
    elif expected is None or now - updated <= 90:
        status = "updating"
    else:
        status = "behind"
    return {"status": status, "checked_at": received, "displayed": painted, "expected": expected}
