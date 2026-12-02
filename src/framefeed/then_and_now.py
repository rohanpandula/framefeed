"""Select occasional, visually matched early and recent diptychs."""

from __future__ import annotations

import hashlib
import math
from datetime import UTC, datetime
from typing import Any

import numpy as np

from .diptych import DiptychPicker
from .theme import theme_key

EARLY_DAYS = 56
RECENT_DAYS = 60
MIN_GAP_DAYS = 90
MIN_SIMILARITY = 0.70
MIN_ABSOLUTE_SIMILARITY = 0.45
CALIBRATION_MIN_PAIRS = 25
INTERVAL_SLOTS = 12
FEATURE_HISTORY = 96
SHORTLIST_SIZE = 96
TOP_POOL = 12


def similarity_threshold(gap_similarities: np.ndarray) -> float:
    """Adapt the match floor to the encoder's cosine spread (OpenAI CLIP vs SigLIP 2)."""
    if gap_similarities.size < CALIBRATION_MIN_PAIRS:
        return MIN_SIMILARITY
    p90 = float(np.percentile(gap_similarities, 90))
    return min(MIN_SIMILARITY, max(MIN_ABSOLUTE_SIMILARITY, p90))

Photo = dict[str, Any]
Pair = tuple[Photo, Photo]


def face_framing(analysis: dict[str, Any]) -> tuple[int, float, float, float]:
    faces = []
    for face in analysis.get("faces", []):
        box = face.get("box")
        if isinstance(box, list) and len(box) == 4:
            left, top, right, bottom = box
            if right > left and bottom > top:
                area = (right - left) * (bottom - top)
                faces.append((area, (left + right) / 2, (top + bottom) / 2))
    if not faces:
        return 0, 0.5, 0.5, 0.0
    area, x, y = max(faces)
    return len(faces), x, y, area**0.5


def framing_distance(early: dict[str, Any], recent: dict[str, Any]) -> float:
    n, x, y, size = face_framing(early)
    other_n, other_x, other_y, other_size = face_framing(recent)
    count = 0.2 * min(2, abs(n - other_n))
    if not n or not other_n:
        return count
    # Mirrored poses can work side by side as well as matching positions.
    horizontal = min(abs(x - other_x), abs(1 - x - other_x))
    return min(1.0, count + horizontal + abs(y - other_y) + abs(size - other_size))


def choose_then_and_now(
    picker: DiptychPicker,
    inventory: list[Photo],
    state: dict[str, Any],
    analysis: dict[str, Any],
    *,
    rotation: int,
    now: float,
    slot: int,
    mode: str,
    repeat_window: int,
) -> Pair | None:
    if mode != "rotation" or picker.birth is None or picker.themes is None:
        return None
    last_feature = state.get("then_and_now") or {}
    last_slot = last_feature.get("slot")
    if last_slot == slot:
        by_id = {photo["id"]: photo for photo in inventory}
        early = by_id.get(last_feature.get("early"))
        recent = by_id.get(last_feature.get("recent"))
        if early and recent:
            return early, recent
        return None
    if state.get("published_slot") == slot and state.get("published_mode") == "rotation":
        return None
    if isinstance(last_slot, int) and 0 < slot - last_slot < INTERVAL_SLOTS:
        return None

    vectors = picker.themes.load(rotation)
    if not vectors:
        return None
    today = datetime.fromtimestamp(now, UTC).date()
    excluded = set(last_feature.get("history") or [])
    if repeat_window > 0:
        for field in ("display_history", "diptych_history"):
            excluded.update((state.get(field) or [])[-repeat_window:])

    early_items, recent_items = [], []
    for photo in inventory:
        if photo["id"] in excluded:
            continue
        vector = vectors.get(theme_key(photo.get("relative", ""), photo["mtime"]))
        if vector is None:
            continue
        detail = picker.details(photo, rotation)
        if detail is None or detail.aspect > 1.001 or detail.taken is None:
            continue
        age = (detail.taken - picker.birth).days
        if 0 <= age < EARLY_DAYS:
            early_items.append((photo, detail.taken.toordinal(), vector))
        elif age >= MIN_GAP_DAYS and 0 <= (today - detail.taken).days <= RECENT_DAYS:
            recent_items.append((photo, detail.taken.toordinal(), vector))
    if not early_items or not recent_items:
        return None

    similarities = np.stack([row[2] for row in early_items]) @ np.stack(
        [row[2] for row in recent_items]
    ).T
    early_days = np.array([row[1] for row in early_items])
    recent_days = np.array([row[1] for row in recent_items])
    gap_mask = recent_days - early_days[:, None] >= MIN_GAP_DAYS
    if not gap_mask.any():
        return None
    threshold = similarity_threshold(similarities[gap_mask])
    valid = gap_mask & (similarities >= threshold)
    rows, columns = np.where(valid)
    if not len(rows):
        return None
    scores = similarities[rows, columns]
    shortlist = np.argsort(scores, kind="stable")[-SHORTLIST_SIZE:][::-1]
    ranked = []
    for index in shortlist:
        early = early_items[rows[index]][0]
        recent = recent_items[columns[index]][0]
        first = picker.thumbnail(early, rotation)
        second = picker.thumbnail(recent, rotation)
        if first is None or second is None:
            continue
        palette = float(np.abs(first.palette - second.palette).sum() / 2)
        if (first.difference_hash ^ second.difference_hash).bit_count() <= 6 and palette < 0.12:
            continue
        framing = framing_distance(analysis.get(early["id"], {}), analysis.get(recent["id"], {}))
        score = 0.78 * (1 - float(scores[index])) + 0.14 * palette + 0.08 * framing
        ranked.append((score, early["id"], recent["id"], early, recent))
    if not ranked:
        return None
    ranked.sort()
    pool = ranked[:TOP_POOL]
    match = min(
        pool,
        key=lambda row: (
            _slot_priority(slot, row[1], row[2], weight=max(0.05, 1.0 - row[0])),
            row[1],
            row[2],
        ),
    )
    return match[3], match[4]


def _slot_priority(slot: int, early_id: str, recent_id: str, *, weight: float) -> float:
    payload = f"framefeed-then-and-now:{slot}:{early_id}:{recent_id}".encode()
    digest = hashlib.sha256(payload).digest()
    uniform = (int.from_bytes(digest[:8], "big") + 1) / (2**64 + 1)
    return -math.log(uniform) / weight


def record_then_and_now(state: dict[str, Any], pair: Pair, slot: int) -> None:
    previous = state.get("then_and_now") or {}
    early, recent = (photo["id"] for photo in pair)
    current = (previous.get("slot"), previous.get("early"), previous.get("recent"))
    if current == (slot, early, recent):
        return
    history = previous.get("history") or []
    state["then_and_now"] = {
        "slot": slot,
        "early": early,
        "recent": recent,
        "history": (history + [early, recent])[-FEATURE_HISTORY:],
    }
