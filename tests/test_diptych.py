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
from framefeed.then_and_now import MIN_ABSOLUTE_SIMILARITY, MIN_SIMILARITY, similarity_threshold
from scripts.index_diptych_themes import preprocess_image, save_index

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


def test_theme_index_invalidates_when_model_signature_changes(tmp_path):
    index_path = tmp_path / "themes.npz"
    save_index(index_path, 0, {"k1": np.ones(4, dtype=np.float32)}, "sig-old")
    index = ThemeIndex(index_path)
    assert "k1" in index.load(0, model_signature="sig-old")
    assert index.load(0, model_signature="sig-new") == {}
    assert "k1" in index.load(0)


def test_preprocess_image_honors_siglip2_squash_and_clip_shortest():
    image = Image.new("RGB", (200, 400), "white")
    ImageDraw.Draw(image).rectangle((0, 0, 199, 60), fill="red")
    squash_cfg = {
        "size": [384, 384],
        "mean": [0.5, 0.5, 0.5],
        "std": [0.5, 0.5, 0.5],
        "interpolation": "bicubic",
        "resize_mode": "squash",
    }
    squashed = preprocess_image(image, squash_cfg)
    assert squashed.shape == (1, 3, 384, 384)
    # Top red band is preserved under squash (not center-cropped away).
    assert squashed[0, 0, 5, 192] > 0.8 and squashed[0, 1, 5, 192] < -0.5

    shortest_cfg = {**squash_cfg, "size": [224, 224], "resize_mode": "shortest"}
    cropped = preprocess_image(image, shortest_cfg)
    assert cropped.shape == (1, 3, 224, 224)
    # Top red band is center-cropped away under shortest.
    assert cropped[0, 1, 5, 112] > 0.8


def test_then_and_now_similarity_threshold_adapts_across_encoders():
    assert similarity_threshold(np.array([0.8, 0.9])) == MIN_SIMILARITY
    openai_like = np.linspace(0.55, 0.85, 100)
    assert similarity_threshold(openai_like) == MIN_SIMILARITY
    siglip2_like = np.linspace(0.20, 0.60, 100)
    adapted = similarity_threshold(siglip2_like)
    assert MIN_ABSOLUTE_SIMILARITY <= adapted < MIN_SIMILARITY
    very_low = np.linspace(0.05, 0.30, 100)
    assert similarity_threshold(very_low) == MIN_ABSOLUTE_SIMILARITY
