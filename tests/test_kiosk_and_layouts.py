import json
import re
from dataclasses import replace
from datetime import UTC, date, datetime

import numpy as np
import pytest
from PIL import ExifTags, Image, ImageDraw

from framefeed.age_captions import age_caption
from framefeed.app import (
    MAX_FEATURED_QUEUE,
    Config,
    Worker,
    add_exif_capture_dates,
    choose_photo,
    effective_recency_age_days,
    image_inventory,
    recency_weight,
    render_analyzed_photo,
    update_inventory_state,
)
from framefeed.diptych import DiptychPicker, render_diptych
from framefeed.frameops import display_health, normalize_crop
from framefeed.kiosk import KIOSK_VERSION, kiosk_html
from framefeed.layout_balance import HISTORY_KEY, WINDOW, pairing_allowed, record_rotation_layout
from framefeed.theme import INDEX_DIR, INDEX_NAME, ThemeIndex, theme_key
from framefeed.then_and_now import FEATURE_HISTORY, choose_then_and_now, record_then_and_now


def _save_photo(path, size, color, captured, mark=None):
    image = Image.new("RGB", size, color)
    if mark:
        ImageDraw.Draw(image).rectangle(mark, fill="white")
    exif = image.getexif()
    exif[ExifTags.IFD.Exif] = {ExifTags.Base.DateTimeOriginal: f"{captured} 12:00:00"}
    image.save(path, exif=exif)


def test_kiosk_html_embeds_version_and_auto_reload_guard():
    assert re.fullmatch(r"[a-f0-9]{12}", KIOSK_VERSION)
    html = kiosk_html("frame-0123456789abcdef.jpg", 1920, 1080)
    assert f'var kioskVersion = "{KIOSK_VERSION}";' in html
    assert "maybeReload(frame.kiosk_version)" in html
    assert "ff_reload_version" in html
    assert "window.location.replace" in html
    assert "/admin/api/display-checkin" in html

    custom = kiosk_html("frame-0123456789abcdef.jpg", 1920, 1080, version="deadbeef1234")
    assert 'var kioskVersion = "deadbeef1234";' in custom


def test_worker_publishes_kiosk_version_in_current_json(tmp_path):
    photos = tmp_path / "photos"
    photos.mkdir()
    secret_file = tmp_path / "secret"
    secret = "a" * 64
    secret_file.write_text(secret, encoding="utf-8")
    Image.new("RGB", (320, 180), "navy").save(photos / "sample.jpg")

    cfg = replace(
        Config.from_environment(),
        photo_dir=photos,
        site_root=tmp_path / "site",
        state_dir=tmp_path / "state",
        frame_secret_file=secret_file,
        album_url_file=tmp_path / "unused",
        width=1920,
        height=1080,
        face_detector="none",
        analysis_batch_size=0,
    )
    Worker(cfg, clock=lambda: 10_000).run_once()

    manifest = json.loads((tmp_path / "site" / secret / "current.json").read_text(encoding="utf-8"))
    kiosk = (tmp_path / "site" / secret / "kiosk.html").read_text(encoding="utf-8")
    assert manifest["kiosk_version"] == KIOSK_VERSION
    assert f'var kioskVersion = "{KIOSK_VERSION}";' in kiosk


def test_age_captions_weeks_and_half_month_steps():
    birth = date(2025, 5, 7)
    today = date(2026, 5, 7)
    assert age_caption(None, birth, today) == ""
    assert age_caption(date(2025, 5, 6), birth, today) == ""
    assert age_caption(date(2025, 5, 10), birth, today) == "Under 1 week"
    assert age_caption(date(2025, 5, 14), birth, today) == "1 week"
    assert age_caption(date(2025, 5, 28), birth, today) == "3 weeks"
    assert age_caption(date(2025, 6, 7), birth, today) == "1 month"
    assert age_caption(date(2025, 6, 22), birth, today) == "1½ months"
    assert age_caption(date(2025, 11, 7), birth, today) == "6 months"


def test_diptych_renders_captions_and_manual_crop(tmp_path):
    left = tmp_path / "left.jpg"
    right = tmp_path / "right.jpg"
    _save_photo(left, (300, 400), "navy", "2025:05:21")
    _save_photo(right, (300, 400), "darkred", "2025:11:07")
    output = tmp_path / "diptych.jpg"

    layout = render_diptych(
        left,
        right,
        output,
        1920,
        1080,
        0,
        88,
        trim_matte=True,
        saved_crops=({"x": 0.5, "y": 0.5, "zoom": 1.5}, None),
        age_labels=("2 weeks", "6 months"),
    )
    assert layout == "diptych"
    with Image.open(output) as rendered:
        assert rendered.size == (1920, 1080)


def test_diptych_env_enables_from_birth_date_unless_explicitly_disabled(tmp_path, monkeypatch):
    monkeypatch.delenv("FRAME_DIPTYCH_ENABLED", raising=False)
    monkeypatch.setenv("FRAME_DIPTYCH_BIRTH_DATE", "2020-01-01")
    picker = DiptychPicker.from_environment(tmp_path)
    assert picker is not None and picker.birth == date(2020, 1, 1)

    monkeypatch.setenv("FRAME_DIPTYCH_ENABLED", "0")
    assert DiptychPicker.from_environment(tmp_path) is None


def test_rolling_half_cap_then_and_now_and_solo_uploads(tmp_path, monkeypatch):
    monkeypatch.setenv("FRAME_DIPTYCH_ENABLED", "1")
    monkeypatch.setenv("FRAME_DIPTYCH_BIRTH_DATE", "2020-01-01")
    monkeypatch.setenv("FRAME_TRIM_WHITE_MATTE", "1")

    photos = tmp_path / "photos"
    photos.mkdir()
    secret = tmp_path / "secret"
    secret.write_text("a" * 64, encoding="utf-8")

    _save_photo(photos / "early.jpg", (300, 400), "navy", "2020:01:15", (20, 30, 170, 230))
    _save_photo(photos / "recent.jpg", (300, 400), "navy", "2020:11:18", (135, 80, 260, 320))
    _save_photo(photos / "extra.jpg", (300, 400), "darkgreen", "2020:11:20", (48, 90, 150, 170))
    _save_photo(photos / "third.jpg", (300, 400), "darkred", "2020:11:29", (40, 280, 240, 350))

    cfg = replace(
        Config.from_environment(),
        photo_dir=photos,
        site_root=tmp_path / "site",
        state_dir=tmp_path / "state",
        frame_secret_file=secret,
        album_url_file=tmp_path / "unused",
        width=1920,
        height=1080,
        rotation_seconds=300,
        new_photo_hold_seconds=300,
        face_detector="none",
        analysis_batch_size=0,
        repeat_window=0,
    )
    index = cfg.state_dir / INDEX_DIR / INDEX_NAME
    index.parent.mkdir(parents=True)
    by_name = {item["path"].stem: item for item in image_inventory(photos)}
    vectors = {
        "early": (1.0, 0.0),
        "recent": (0.98, float(np.sqrt(1 - 0.98**2))),
        "extra": (0.0, 1.0),
        "third": (0.0, 1.0),
    }
    np.savez(
        index,
        keys=[theme_key(by_name[name]["relative"], by_name[name]["mtime"]) for name in vectors],
        vectors=list(vectors.values()),
        rotation=0,
    )

    now = datetime(2020, 12, 1, tzinfo=UTC).timestamp()
    worker = Worker(cfg)
    worker.state["seen"] = {item["id"]: now - 10_000 for item in by_name.values()}

    worker.publish(now)
    assert worker.state["published_layout"] != "diptych"
    assert "then_and_now" not in worker.state

    worker.publish(now + 300)
    assert worker.state["published_layout"] == "diptych"
    assert worker.state["then_and_now"]["early"] == by_name["early"]["id"]
    assert worker.state[HISTORY_KEY][-1]["paired"] is True

    _save_photo(photos / "fresh.jpg", (300, 400), "navy", "2020:11:30", (100, 110, 240, 200))
    worker.publish(now + 301)
    assert worker.state["published_mode"] == "new"
    assert worker.state["published_layout"] != "diptych"
    assert "diptych" not in worker.state

    for slot in range(3, 20):
        worker.publish(now + 300 * slot)
        counts = worker.state[HISTORY_KEY]
        assert len(counts) <= WINDOW
        assert 2 * sum(item["paired"] for item in counts) <= len(counts)


def test_manual_crop_and_display_health_states(tmp_path):
    assert normalize_crop({"x": 0.25, "y": 0.75, "zoom": 2}) == {"x": 0.25, "y": 0.75, "zoom": 2}
    with pytest.raises(ValueError):
        normalize_crop({"x": 0.5, "y": 0.5, "zoom": 4})

    source = tmp_path / "photo.jpg"
    target = tmp_path / "out.jpg"
    Image.new("RGB", (600, 400), "teal").save(source)
    cfg = replace(Config.from_environment(), width=1920, height=1080)
    assert (
        render_analyzed_photo(
            source, target, cfg, None, saved_crop={"x": 0.5, "y": 0.5, "zoom": 1.5}
        )
        == "manual-crop"
    )

    state = {"published_frame": "frames/frame-0123456789abcdef.jpg", "published_at": 1000.0}
    assert display_health(tmp_path, state, 1010.0)["status"] == "waiting_for_first_checkin"

    (tmp_path / "display-checkin.json").write_text(
        json.dumps({"revision": "0123456789abcdef", "checked_at": 1005.0}),
        encoding="utf-8",
    )
    assert display_health(tmp_path, state, 1010.0)["status"] == "current"
    assert display_health(tmp_path, state, 1200.0)["status"] == "no_recent_checkin"

    (tmp_path / "display-checkin.json").write_text(
        json.dumps({"revision": "fedcba9876543210", "checked_at": 1050.0}),
        encoding="utf-8",
    )
    assert display_health(tmp_path, state, 1055.0)["status"] == "updating"
    assert display_health(tmp_path, state, 1100.0)["status"] == "behind"


def test_pairing_allowed_preserves_current_slot_layout():
    state = {"published_slot": 5, "published_mode": "rotation", "published_layout": "diptych"}
    assert pairing_allowed(state, 5, "rotation") is True
    assert pairing_allowed(state, 5, "new") is False
    record_rotation_layout(state, 5, "rotation")
    assert state[HISTORY_KEY] == [{"slot": 5, "paired": True}]


def test_upload_batch_queues_all_new_photos_up_to_cap():
    inventory = [{"id": "base", "mtime": 1.0}]
    state: dict = {}
    update_inventory_state(state, inventory, now=100.0, hold_seconds=300)
    assert state["featured"]["id"] == "base"
    assert "featured_queue" not in state

    # A 4-photo upload drop after the initial hold expires features all 4 in order.
    batch = [{"id": f"new-{i}", "mtime": 200.0 + i} for i in range(4)]
    inventory.extend(batch)
    update_inventory_state(state, inventory, now=500.0, hold_seconds=300)
    seen_order = []
    for step in range(4):
        now = 500.0 + step * 300.0
        update_inventory_state(state, inventory, now=now, hold_seconds=300)
        chosen, mode = choose_photo(inventory, state, now=now + 10.0, rotation_seconds=300)
        assert mode == "new"
        seen_order.append(chosen["id"])
    assert seen_order == ["new-0", "new-1", "new-2", "new-3"]
    assert "featured_queue" not in state

    # A 20-photo drop is bounded to MAX_FEATURED_QUEUE newest items.
    big_drop = [{"id": f"drop-{i:02d}", "mtime": 3000.0 + i} for i in range(20)]
    inventory.extend(big_drop)
    update_inventory_state(state, inventory, now=5000.0, hold_seconds=300)
    assert state["featured"]["id"] == f"drop-{20 - MAX_FEATURED_QUEUE:02d}"
    assert len(state["featured_queue"]) == MAX_FEATURED_QUEUE - 1


def test_bulk_library_import_advances_baseline_and_uses_exif_recency(tmp_path):
    photos = tmp_path / "photos"
    photos.mkdir()
    _save_photo(photos / "old.jpg", (200, 150), "navy", "2025:01:01")
    _save_photo(photos / "recent.jpg", (200, 150), "teal", "2025:06:28")
    inventory = image_inventory(photos)
    cache: dict = {}
    add_exif_capture_dates(inventory, cache)
    by_name = {item["path"].stem: item for item in inventory}
    assert by_name["recent"]["date_created"] > by_name["old"]["date_created"]

    now = datetime(2025, 7, 1, tzinfo=UTC).timestamp()
    state = {
        "seen": {item["id"]: now - 3600 for item in inventory},
        "recency_baseline_cutoff": now - 3600,
    }
    old_age = effective_recency_age_days(by_name["old"], state, now)
    recent_age = effective_recency_age_days(by_name["recent"], state, now)
    assert old_age > 170
    assert recent_age < 5
    assert recency_weight(recent_age) > 5 * recency_weight(old_age)

    # Connecting a large archive after a 1-photo setup advances recency_baseline_cutoff.
    bulk_state: dict = {"seen": {"setup-test": 100.0}, "recency_baseline_cutoff": 100.0}
    bulk_inv = [{"id": "setup-test", "mtime": 1.0}] + [
        {"id": f"archive-{i}", "mtime": 10.0 + i} for i in range(60)
    ]
    update_inventory_state(bulk_state, bulk_inv, now=10_000.0, hold_seconds=300)
    assert bulk_state["recency_baseline_cutoff"] == 10_000.0
    assert "featured_queue" not in bulk_state


def test_then_and_now_rotates_variety_and_tracks_long_history(tmp_path):
    photos = tmp_path / "photos"
    photos.mkdir()
    for i in range(5):
        _save_photo(
            photos / f"early_{i}.jpg",
            (300, 400),
            (20 * i, 40, 120),
            "2020:01:15",
            (15 + i * 10, 20, 140, 220),
        )
        _save_photo(
            photos / f"recent_{i}.jpg",
            (300, 400),
            (20 * i, 40, 120),
            "2020:11:20",
            (150, 90 + i * 15, 280, 340),
        )
    inventory = image_inventory(photos)
    index = tmp_path / INDEX_DIR / INDEX_NAME
    index.parent.mkdir(parents=True)
    np.savez(
        index,
        keys=[theme_key(item["relative"], item["mtime"]) for item in inventory],
        vectors=[(1.0, 0.0) for _ in inventory],
        rotation=0,
    )
    picker = DiptychPicker(date(2020, 1, 1), ThemeIndex(index))
    now = datetime(2020, 12, 1, tzinfo=UTC).timestamp()
    state: dict = {}
    chosen_pairs = set()
    for step in range(4):
        slot = 100 + step * 12
        pair = choose_then_and_now(
            picker,
            inventory,
            state,
            {},
            rotation=0,
            now=now,
            slot=slot,
            mode="rotation",
            repeat_window=0,
        )
        assert pair is not None
        # Deterministic within the same slot before recording.
        again = choose_then_and_now(
            picker,
            inventory,
            state,
            {},
            rotation=0,
            now=now,
            slot=slot,
            mode="rotation",
            repeat_window=0,
        )
        assert again == pair
        chosen_pairs.add((pair[0]["id"], pair[1]["id"]))
        record_then_and_now(state, pair, slot)
    assert len(chosen_pairs) == 4
    assert FEATURE_HISTORY >= 96

