"""Pair and lay out upright photos for a landscape frame."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np
from PIL import ExifTags, Image, ImageDraw, ImageOps, ImageStat

from .age_captions import draw_age_caption
from .frameops import crop_box
from .matte import trim_white_matte
from .theme import INDEX_DIR, INDEX_NAME, ThemeIndex, theme_key

PAIRING_VERSION = 2


@dataclass(frozen=True)
class PhotoDetails:
    aspect: float
    taken: date | None


@dataclass(frozen=True)
class ThumbnailDetails:
    palette: np.ndarray
    difference_hash: int


def photo_details(path: Path, rotation: int) -> PhotoDetails:
    with Image.open(path) as photo:
        width, height = photo.size
        exif = photo.getexif()
        if exif.get(ExifTags.Base.Orientation, 1) in {5, 6, 7, 8}:
            width, height = height, width
        if rotation in {90, 270}:
            width, height = height, width
        nested = exif.get_ifd(ExifTags.IFD.Exif)
        original = nested.get(
            ExifTags.Base.DateTimeOriginal, exif.get(ExifTags.Base.DateTimeOriginal)
        )
    try:
        taken = datetime.strptime(str(original).strip(" \x00"), "%Y:%m:%d %H:%M:%S").date()
    except ValueError:
        taken = None
    return PhotoDetails(width / height, taken)


def age_penalty(first: date | None, second: date | None, birth: date | None) -> float:
    if birth is None:
        return 0.0
    if first is None or second is None:
        return 0.5
    younger = (min(first, second) - birth).days
    days = abs((first - second).days)
    return min(1.0, days / (28 if younger < 31 else 84))


def oriented(photo: Image.Image, rotation: int) -> Image.Image:
    image = ImageOps.exif_transpose(photo).convert("RGB")
    return image.rotate(-rotation, expand=True) if rotation else image


def thumbnail_details(path: Path, rotation: int) -> ThumbnailDetails:
    with Image.open(path) as photo:
        photo.draft("RGB", (128, 128))
        image = trim_white_matte(oriented(photo, rotation))
    image.thumbnail((48, 48))
    hsv = np.asarray(image.convert("HSV")).reshape(-1, 3)
    hue, saturation, value = hsv.astype(np.int16).T
    bins = np.where(saturation < 28, value // 64, 4 + (hue // 32) * 2 + (value >= 128))
    palette = np.bincount(bins, minlength=20) / len(bins)
    grayscale = image.convert("L").resize((9, 8)).tobytes()
    bits = 0
    for row in range(8):
        for column in range(8):
            position = row * 9 + column
            bits = (bits << 1) | (grayscale[position] > grayscale[position + 1])
    return ThumbnailDetails(palette, bits)


def face_scale(analysis: dict[str, Any]) -> float:
    boxes = [face.get("box") for face in analysis.get("faces", [])]
    return max(((b[2] - b[0]) * (b[3] - b[1]) for b in boxes if b and len(b) == 4), default=0)


class DiptychPicker:
    def __init__(self, birth: date | None = None, themes: ThemeIndex | None = None):
        self.birth = birth
        self.themes = themes
        self.photos: dict[tuple[str, float, int], PhotoDetails | None] = {}
        self.thumbnails: dict[tuple[str, float, int], ThumbnailDetails | None] = {}

    @classmethod
    def from_environment(cls, state_dir: Path | None = None) -> DiptychPicker | None:
        enabled = os.getenv("FRAME_DIPTYCH_ENABLED", "").strip().lower()
        birth = os.getenv("FRAME_DIPTYCH_BIRTH_DATE", "").strip()
        if enabled in {"0", "false", "no"}:
            return None
        if enabled not in {"1", "true", "yes"} and not birth:
            return None
        index = ThemeIndex(state_dir / INDEX_DIR / INDEX_NAME) if state_dir is not None else None
        return cls(date.fromisoformat(birth) if birth else None, index)

    def details(self, item: dict[str, Any], rotation: int) -> PhotoDetails | None:
        key = (item["id"], item["mtime"], rotation)
        if key not in self.photos:
            try:
                self.photos[key] = photo_details(item["path"], rotation)
            except (OSError, ValueError, SyntaxError, TypeError, Image.DecompressionBombError):
                self.photos[key] = None
        return self.photos[key]

    def thumbnail(self, item: dict[str, Any], rotation: int) -> ThumbnailDetails | None:
        key = (item["id"], item["mtime"], rotation)
        if key not in self.thumbnails:
            try:
                self.thumbnails[key] = thumbnail_details(item["path"], rotation)
            except (OSError, ValueError, SyntaxError, TypeError, Image.DecompressionBombError):
                self.thumbnails[key] = None
        return self.thumbnails[key]

    def choose(
        self,
        primary: dict[str, Any],
        inventory: list[dict[str, Any]],
        state: dict[str, Any],
        analysis: dict[str, Any],
        *,
        rotation: int,
        now: float,
        mode: str,
        repeat_window: int,
    ) -> dict[str, Any] | None:
        first = self.details(primary, rotation)
        if first is None or first.aspect > 1.001:
            return None
        today = datetime.fromtimestamp(now, UTC).date()
        taken = first.taken if first.taken and first.taken <= today else None
        previous = state.get("diptych") or {}
        if (
            previous.get("primary") == primary["id"]
            and previous.get("mode") == mode
            and previous.get("version") == PAIRING_VERSION
        ):
            partner = next(
                (item for item in inventory if item["id"] == previous.get("partner")), None
            )
            if partner is not None:
                details = self.details(partner, rotation)
                if details is not None and details.aspect <= 1.001:
                    return partner

        excluded = set()
        if repeat_window:
            excluded.update((state.get("display_history") or [])[-repeat_window:])
            excluded.update((state.get("diptych_history") or [])[-repeat_window:])
        seen = state.get("seen") or {}
        batch = seen.get(primary["id"]) if mode == "new" else None
        vectors = self.themes.load(rotation) if self.themes else {}

        def embedding(item: dict[str, Any]) -> np.ndarray | None:
            return vectors.get(theme_key(item.get("relative", ""), item["mtime"]))

        primary_vector = embedding(primary)
        candidates = []
        for item in inventory:
            if item["id"] == primary["id"] or item["id"] in excluded:
                continue
            details = self.details(item, rotation)
            if details is None or details.aspect > 1.001:
                continue
            day = details.taken if details.taken and details.taken <= today else None
            same_batch = batch is not None and seen.get(item["id"]) == batch
            partner_vector = embedding(item) if primary_vector is not None else None
            theme = (
                1 - float(primary_vector @ partner_vector)
                if primary_vector is not None and partner_vector is not None
                else None
            )
            candidates.append((theme, age_penalty(taken, day, self.birth), same_batch, item))

        if not candidates:
            return None
        primary_thumbnail = self.thumbnail(primary, rotation)
        if primary_thumbnail is None:
            return None
        primary_analysis = analysis.get(primary["id"], {})
        primary_scale = face_scale(primary_analysis)
        if primary_vector is not None:
            # CLIP narrows the search across all indexed portraits before decoding thumbnails.
            candidates.sort(key=lambda row: (row[0] is None, row[0] or 0, row[3]["id"]))
            candidates = candidates[:48]
        has_themes = any(row[0] is not None for row in candidates)
        ranked = []
        for theme, age, same_batch, item in candidates:
            photo_id = item["id"]
            thumbnail = self.thumbnail(item, rotation)
            if thumbnail is None:
                continue
            color = float(np.abs(primary_thumbnail.palette - thumbnail.palette).sum() / 2)
            distance = (primary_thumbnail.difference_hash ^ thumbnail.difference_hash).bit_count()
            if distance <= 6 and color < 0.12:
                continue
            other_analysis = analysis.get(photo_id, {})
            scale = face_scale(other_analysis)
            contrast = min(abs(primary_scale - scale), 0.25) if primary_scale and scale else 0
            if theme is None:
                # While the index catches up, use existing face detections as a subject cue.
                theme = 0.65 if has_themes else 0.18 * (bool(primary_scale) != bool(scale))
            score = 0.72 * theme + 0.28 * color + 0.035 * age - 0.08 * contrast - 0.015 * same_batch
            ranked.append((score, photo_id, item))
        return min(ranked)[2] if ranked else None


def record_diptych(
    state: dict[str, Any], primary: str, partner: str | None, mode: str, repeat_window: int
) -> None:
    if partner is None:
        state.pop("diptych", None)
        return
    pair = {"primary": primary, "partner": partner, "mode": mode, "version": PAIRING_VERSION}
    if state.get("diptych") != pair:
        history = state.get("diptych_history") or []
        state["diptych_history"] = (history + [partner])[-max(1, repeat_window) :]
    state["diptych"] = pair


def render_diptych(
    first: Path,
    second: Path,
    destination: Path,
    width: int,
    height: int,
    rotation: int,
    quality: int,
    *,
    trim_matte: bool = False,
    saved_crops: tuple[dict[str, float] | None, dict[str, float] | None] = (None, None),
    age_labels: tuple[str, str] = ("", ""),
) -> str:
    pictures = []
    for path, saved in zip((first, second), saved_crops, strict=True):
        with Image.open(path) as photo:
            image = oriented(photo, rotation)
        if saved is not None:
            image = image.crop(crop_box(*image.size, image.width / image.height, saved))
        elif trim_matte:
            image = trim_white_matte(image)
        pictures.append(image)
    margin = max(8, round(height * 0.025))
    gap = max(8, round(height * 0.018))
    aspects = [picture.width / picture.height for picture in pictures]
    caption_height = max(20, round(height * 0.061)) if any(age_labels) else 0
    row_height = min(
        height - 2 * margin - caption_height,
        int((width - 2 * margin - gap) / sum(aspects)),
    )
    row_widths = [max(1, int(row_height * aspect)) for aspect in aspects]
    colors = [ImageStat.Stat(picture.resize((12, 12))).mean for picture in pictures]
    background = tuple(round(15 + (a + b) * 0.12) for a, b in zip(*colors, strict=True))
    canvas = Image.new("RGB", (width, height), background)
    x = (width - sum(row_widths) - gap) // 2
    y = (height - row_height - caption_height) // 2
    draw = ImageDraw.Draw(canvas)
    for picture, tile_width, label in zip(pictures, row_widths, age_labels, strict=True):
        tile = picture.resize((tile_width, row_height), Image.Resampling.LANCZOS)
        canvas.paste(tile, (x, y))
        draw_age_caption(
            draw,
            label,
            x + tile_width / 2,
            y + row_height + caption_height / 2,
            tile_width,
            caption_height,
        )
        x += tile_width + gap

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".jpg", delete=False) as handle:
        temporary = Path(handle.name)
    try:
        canvas.save(temporary, format="JPEG", quality=quality, optimize=True, subsampling=0)
        os.chmod(temporary, 0o644)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    return "diptych"
