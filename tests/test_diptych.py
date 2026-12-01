from dataclasses import replace
from datetime import UTC, date, datetime

import numpy as np
from PIL import ExifTags, Image, ImageDraw

from framefeed.app import Config, render_analyzed_photo
from framefeed.diptych import (
    DiptychPicker,
    age_penalty,
    photo_details,
    record_diptych,
    render_diptych,
)
from framefeed.matte import white_matte_box
from framefeed.theme import ThemeIndex, theme_key

BIRTH = date(2001, 1, 1)


def write_photo(path, size, color, date_string, mark=None, rotation=None):
    image = Image.new("RGB", size, color)
    if mark:
        ImageDraw.Draw(image).rectangle(mark, fill="white")
    exif = image.getexif()
    exif[ExifTags.IFD.Exif] = {ExifTags.Base.DateTimeOriginal: f"{date_string} 12:00:00"}
    if rotation:
        exif[ExifTags.Base.Orientation] = rotation
    image.save(path, exif=exif)
    return {"id": path.stem, "mtime": path.stat().st_mtime, "path": path, "relative": path.name}


def test_age_is_a_bounded_preference():
    assert age_penalty(BIRTH, date(2001, 1, 8), BIRTH) < age_penalty(BIRTH, date(2001, 4, 1), BIRTH)
    assert age_penalty(BIRTH, None, BIRTH) == 0.5
    assert age_penalty(BIRTH, None, None) == 0


def test_diptychs_can_be_enabled_without_a_birthday(tmp_path, monkeypatch):
    monkeypatch.delenv("FRAME_DIPTYCH_ENABLED", raising=False)
    assert DiptychPicker.from_environment(tmp_path) is None
    monkeypatch.setenv("FRAME_DIPTYCH_ENABLED", "1")
    monkeypatch.delenv("FRAME_DIPTYCH_BIRTH_DATE", raising=False)
    picker = DiptychPicker.from_environment(tmp_path)
    assert picker is not None and picker.birth is None


def test_selector_matches_theme_across_ages_and_holds_pair(tmp_path):
    primary = write_photo(
        tmp_path / "primary.jpg", (150, 100), "green", "2001:01:02", (5, 6, 45, 80), 6
    )
    duplicate = write_photo(
        tmp_path / "duplicate.jpg", (150, 100), "green", "2001:01:02", (5, 6, 45, 80), 6
    )
    partner = write_photo(
        tmp_path / "pair.jpg", (100, 100), "green", "2001:07:01", (60, 10, 90, 95)
    )
    same_age = write_photo(
        tmp_path / "nearby.jpg", (100, 150), "green", "2001:01:02", (60, 10, 90, 95)
    )
    assert photo_details(primary["path"], 0).aspect < 1
    state = {"seen": {"primary": 100, "duplicate": 100, "pair": 50, "nearby": 100}}
    photos = [primary, duplicate, partner, same_age]
    index = tmp_path / "themes.npz"
    np.savez(
        index,
        keys=[theme_key(photo["relative"], photo["mtime"]) for photo in photos],
        vectors=[[1, 0], [1, 0], [1, 0], [0, 1]],
        rotation=0,
    )
    picker = DiptychPicker(BIRTH, ThemeIndex(index))
    when = datetime(2002, 1, 1, tzinfo=UTC).timestamp()
    args = {"rotation": 0, "now": when, "mode": "new", "repeat_window": 24}
    chosen = picker.choose(primary, photos, state, {}, **args)
    assert chosen == partner
    record_diptych(state, "primary", "pair", "new", 24)
    assert picker.choose(primary, [primary, partner], state, {}, **args) == partner
    assert state["diptych_history"] == ["pair"]


def test_diptych_fits_portrait_and_square_in_native_frame(tmp_path):
    primary = write_photo(tmp_path / "first.jpg", (100, 150), "red", "2001:01:02")
    partner = write_photo(tmp_path / "second.jpg", (100, 100), "blue", "2001:01:05")
    output = tmp_path / "result.jpg"
    assert render_diptych(primary["path"], partner["path"], output, 1920, 1080, 0, 88) == "diptych"
    with Image.open(output) as result:
        assert result.size == (1920, 1080)
        assert result.getpixel((440, 540))[0] > 180
        assert result.getpixel((1440, 540))[2] > 180


def test_narrow_white_matte_fills_frame_without_changing_original(tmp_path):
    original = tmp_path / "border.jpg"
    photo = Image.new("RGB", (1920, 1080), "white")
    ImageDraw.Draw(photo).rectangle((45, 0, 1874, 1079), fill="navy")
    photo.save(original)
    output = tmp_path / "result.jpg"
    cfg = replace(Config.from_environment(), width=1920, height=1080)
    analysis = {
        "crop": {"mode": "cover-center", "box": [0, 0, 1, 1]},
        "faces": [
            {"box": [0.4, 0.3, 0.6, 0.5]},
        ],
    }
    assert (
        render_analyzed_photo(original, output, cfg, analysis, trim_matte=True)
        == "cover-face-safe-matte-trimmed"
    )
    with Image.open(output) as frame:
        assert frame.size == (1920, 1080)
        assert frame.getpixel((0, 500))[0] < 10
        assert frame.getpixel((1919, 500))[0] < 10
    with Image.open(original) as frame:
        assert frame.getpixel((0, 500))[0] > 240
    ImageDraw.Draw(photo).rectangle((0, 0, 44, 1079), fill="navy")
    assert white_matte_box(photo) == (0, 0, *photo.size)
