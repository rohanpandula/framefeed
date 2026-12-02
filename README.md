# FrameFeed

[![CI](https://github.com/rohanpandula/framefeed/actions/workflows/ci.yml/badge.svg)](https://github.com/rohanpandula/framefeed/actions/workflows/ci.yml)
[![Latest release](https://img.shields.io/github/v/release/rohanpandula/framefeed)](https://github.com/rohanpandula/framefeed/releases)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

**A self-hosted, editorial photo curator for Android Color Screens and Color E-Ink wall frames.**

**[Live Project Site & Interactive Demo →](https://rohanpandula.github.io/framefeed/)**

Most digital photo frames stop at uploading—then leave you with awkward portrait crops, vendor clouds, and a chaotic random shuffle. FrameFeed runs on your own server, treats your wall display like a living family album, and serves a single pre-rendered slide over a lightweight web page so any e-paper display, Android kiosk frame, or tablet can show it without an account or proprietary app.

---

## Highlights

### Editorial Curation & Pacing
- **Upload spotlight queue:** New arrivals jump straight onto the wall as solo slides. Multi-photo upload drops enter a bounded spotlight queue (up to 12 photos) so every shot from an outing gets its own turn, while large bulk archive imports automatically advance the recency baseline without hijacking the frame.
- **Weighted recency rotation:** Favors recent photos with smooth exponential decay while keeping older favorites in rotation and skipping the last `REPEAT_WINDOW` picks (default `24`). Uses Apple Shared Album dates when synced, automatically falls back to cached EXIF `DateTimeOriginal` for local folders, and still gives a fresh boost when you add an older photo later.
- **Slot-stable scheduling:** Selection stays deterministic within each rotation slot (`ROTATION_SECONDS`) so rescans or restarts don't cause random flicker.

### Smart Cropping, Diptychs & Storytelling
- **Face-safe cropping:** The bundled YuNet detector (`FACE_MIN_SCORE=0.60`, or an optional private Immich ML endpoint) crops full-bleed when faces remain safely inside the frame and falls back to the uncropped photo over a subtle blurred background when cropping would cut too much.
- **White-border trimming:** Optional `FRAME_TRIM_WHITE_MATTE=1` detects and trims narrow, uniform white borders (such as scanned prints or bordered exports) during rendering without modifying your original files.
- **Balanced, theme-matched diptychs:** On landscape displays (`FRAME_DIPTYCH_ENABLED=1`), portrait and square photos pair side by side using color palette, face framing, duplicate rejection, and optional local **CLIP (`ViT-B-32`)** visual similarity via OpenVINO. A rolling **6-of-12 cap** keeps diptychs at or below half of regular rotation slides so solo photos keep breathing, while new uploads stay solo.
- **Understated age captions & then-and-now pairs:** Set an optional private `FRAME_DIPTYCH_BIRTH_DATE` (`YYYY-MM-DD`) and FrameFeed prints capture-age captions under diptychs in Cormorant Garamond (*"Under 1 week"*, *"3 weeks"*, *"2½ months"*—completed weeks under one month, floored half-month steps after). With the CLIP theme index enabled, it also surfaces an occasional early-vs-recent comparison (~once every 12 slots) matched by theme and framing, backed by a 48-pair non-repeat memory and slot-seeded variety.

### Zero-Touch Display & Optional Admin Control Panel
- **Self-updating kiosk viewer (`kiosk.html`):** Polls `current.json` every 30 seconds, preloads the next JPEG off-screen before swapping to eliminate flash, posts decoded-slide check-ins from Android WebViews, and **automatically reloads itself** when a newer kiosk frontend bundle is deployed (with cache-busting `?v=` URLs and reload-loop protection).
- **Optional control panel (`/admin/`):** Stays completely disabled unless you configure credentials or a private LAN bypass. Includes a live preview of the current slide, display check-in health, runtime settings overrides, local folder ↔ Apple Shared Album source switching, manual scan/sync triggers, an OpenAPI 3.1 schema, and a **live per-photo manual crop override & reset editor** (works on solo slides or either half of a diptych).

### Privacy by Architecture
- Your original photos, face caches, CLIP index, and secrets stay outside the web root.
- The `web` container (`nginx-unprivileged`, read-only root filesystem) serves only the current pre-rendered JPEG and static viewer behind a 64-character secret path, with `no-store`, `no-referrer`, and `noindex` headers.

---

## How It Works

```text
Local folder or Apple Shared Album
              │
              ▼
   ┌─────────────────────┐      ┌────────────────────────┐
   │  framefeed worker   │◄────►│  Optional CLIP indexer │
   │  • scan & queue     │      │  (OpenVINO CPU / iGPU) │
   │  • YuNet / Immich   │      └────────────────────────┘
   │  • diptych / crop   │
   │  • optional /admin/ │
   └──────────┬──────────┘
              │ writes pre-rendered JPEG + current.json + kiosk.html
              ▼
   ┌─────────────────────┐
   │  nginx (read-only)  │ ──► E-paper frame, Android kiosk, or tablet
   └─────────────────────┘
```

---

## Quick Start

You need Docker with Compose v2, a machine your display can reach, and at least one JPEG, PNG, HEIC, HEIF, or WebP photo. The default setup runs entirely on CPU.

1. **Clone and initialize:**

   ```bash
   git clone https://github.com/rohanpandula/framefeed.git
   cd framefeed
   ./scripts/init.sh
   ```

2. **Add photos or point at an existing folder:**
   Drop photos into `data/photos`, or set `PHOTO_DIR_HOST` in `.env` (for Unraid, see the [Unraid walkthrough](docs/unraid.md)). On Linux, match `PUID` and `PGID` to the owner of `data/` and `secrets/` if they differ from `1000:1000`.

3. **Build and start:**

   ```bash
   docker compose up -d --build
   ```

4. **Open your private frame URL:**
   Use the URL printed by `init.sh` (replacing `YOUR-SERVER-IP` with your host's LAN IP):
   - `/<secret>/` (`index.html`) — simple meta-refresh viewer for e-paper / iframe widgets
   - `/<secret>/kiosk.html` — smooth polling kiosk viewer with preload, auto-reload, and check-ins

   If the page briefly returns `404`, give the worker a moment to render its first slide and check `docker compose logs --tail=50 worker`.

---

## Display Setup

### 1080p LCD, Android Kiosk Frame, or Tablet

Point your kiosk browser or WebView app at `/<your-secret>/kiosk.html`. A 5-minute rotation with a 60-second scan cadence feels responsive for an LCD wall frame:

```dotenv
FRAME_WIDTH=1920
FRAME_HEIGHT=1080
ROTATION_SECONDS=300
NEW_PHOTO_HOLD_SECONDS=300
SCAN_INTERVAL_SECONDS=60
FRAME_DIPTYCH_ENABLED=1
FRAME_TRIM_WHITE_MATTE=1
```

Apply with `docker compose up -d`. The kiosk viewer fetches new slides off-screen every 30 seconds and automatically reloads itself whenever you deploy a newer kiosk bundle.

### Seeed Studio reTerminal E1004

The default output (`1600 × 1200`, 1-hour rotation) is tuned for the reTerminal E1004 in landscape. In SenseCraft HMI, create a **Web** widget, choose **Live iframe**, set dimensions to `1600 × 1200`, and enter your `/<secret>/` URL. Portrait presets and full setup steps are in the [reTerminal E1004 guide](docs/reterminal-e1004.md).

---

## Optional Modules & Features

### Apple Shared Album Sync
Turn on **Public Website** for an album in Apple Photos and save the `icloud.com/sharedalbum` link in `secrets/icloud_shared_album_url` (or configure it through the admin panel). The worker mirrors the largest derivatives anonymously into a writable photo directory. See [Apple Shared Albums and privacy](docs/apple-shared-albums.md) for sync timing and privacy trade-offs.

### Theme-Matched Diptychs & Then-and-Now (CLIP / SigLIP 2 via OpenVINO)
Palette and framing matching work immediately with `FRAME_DIPTYCH_ENABLED=1`. Adding an optional OpenVINO OpenCLIP / **SigLIP 2** visual encoder lets FrameFeed match subjects, settings, and framing—and unlocks early-vs-recent then-and-now comparisons when `FRAME_DIPTYCH_BIRTH_DATE` is set.

1. Point `FRAME_DIPTYCH_MODEL_DIR` at an existing Immich visual model cache (for example `ViT-SO400M-16-SigLIP2-384__webli/visual` for highest quality on an Intel GPU, or `ViT-B-16-SigLIP2-256__webli/visual` / `ViT-B-32__openai/visual` for lightweight CPU use), or download `ViT-B-16-SigLIP2-256` locally (~370 MB):

   ```bash
   mkdir -p models/clip-visual
   model_url=https://huggingface.co/immich-app/ViT-B-16-SigLIP2-256__webli/resolve/main/visual
   curl -fL "$model_url/model.onnx" -o models/clip-visual/model.onnx
   curl -fL "$model_url/preprocess_cfg.json" -o models/clip-visual/preprocess_cfg.json
   ```

2. Start with the theme indexer Compose overlay:

   ```bash
   docker compose -f compose.yaml -f compose.themes.yaml up -d --build
   docker compose -f compose.yaml -f compose.themes.yaml logs -f themes
   ```

The indexer respects `preprocess_cfg.json` (including SigLIP 2's `resize_mode: "squash"`), automatically invalidates the embedding cache when you swap models, caches compiled OpenVINO GPU graphs, and auto-calibrates `then_and_now` cosine thresholds across encoders. Runs on CPU by default and supports Intel GPU acceleration—see the [diptych themes guide](docs/diptych-themes.md).

### Admin Control Panel & Manual Crop Editor
The built-in control panel stays off unless you configure at least one of:
- `secrets/admin_password` (or `ADMIN_PASSWORD`) for browser session login
- `secrets/admin_api_token` for `Authorization: Bearer` API access
- `ADMIN_LAN_BYPASS=1` with `ADMIN_LAN_CIDR` and `ADMIN_LAN_HOST` for direct private-LAN access

Once enabled, it listens on `127.0.0.1:${ADMIN_PORT:-9120}` (`/admin/` and `/admin/api/openapi.json`) and lets you:
- Inspect worker status, current slide preview, and live Android WebView display check-ins
- Adjust zoom/pan manually for the current solo slide or either half of a diptych (or reset back to auto-crop)
- Override rotation, recency, cropping, and batch settings at runtime without restarting the container
- Switch between a local folder and an Apple Shared Album, or trigger an immediate scan/sync

### Remote Face Detection (Immich ML)
Set `FACE_DETECTOR=immich` and `FACE_ANALYSIS_URL` to use an existing private Immich machine-learning endpoint (`FACE_MODEL=buffalo_l` by default). For the experimental foreground-person detector and crop evaluator, see the [Advanced CV benchmark](docs/advanced-cv-benchmark.md).

---

## Configuration Reference

See [`.env.example`](.env.example) for the complete list and [the architecture guide](docs/architecture.md) for rendering and state details.

| Variable | Default | Purpose |
| --- | --- | --- |
| `FRAME_WIDTH`, `FRAME_HEIGHT`, `FRAME_ROTATION` | `1600`, `1200`, `0` | Target display size and clockwise rotation (`0/90/180/270`) |
| `ROTATION_SECONDS`, `NEW_PHOTO_HOLD_SECONDS` | `3600`, `3900` | Regular slot length and solo spotlight hold duration |
| `SCAN_INTERVAL_SECONDS`, `ALBUM_SYNC_INTERVAL_SECONDS` | `300`, `900` | Folder scan interval and Shared Album refresh interval |
| `RECENCY_BOOST`, `RECENCY_DECAY_DAYS`, `REPEAT_WINDOW` | `6`, `21`, `24` | Recency weight curve and recent-slide exclusion window |
| `FACE_DETECTOR`, `FACE_MIN_SCORE`, `FACE_MARGIN_RATIO` | `yunet`, `0.60`, `0.75` | Face detector (`yunet`/`immich`/`none`), confidence floor, safety margin |
| `MIN_CROP_RETAINED_FRACTION`, `MIN_FACE_CROP_RETAINED_FRACTION` | `0.75`, `0.50` | Minimum area kept before falling back to blurred full-photo contain |
| `FRAME_TRIM_WHITE_MATTE` | `0` | Trim narrow uniform white borders (`1` to enable) |
| `FRAME_DIPTYCH_ENABLED` | `0` | Pair portrait/square photos on landscape displays (`1` to enable) |
| `FRAME_DIPTYCH_BIRTH_DATE` | *(empty)* | Optional private `YYYY-MM-DD` date for age captions & then-and-now |
| `FRAME_DIPTYCH_AGE_CAPTIONS`, `FRAME_THEN_AND_NOW_ENABLED` | `1`, `1` | Toggle age captions or then-and-now pairs independently when a birth date is set |
| `ADMIN_PORT`, `ADMIN_SECURE_COOKIE` | `9120`, `0` | Admin HTTP port (bound to `127.0.0.1` in `compose.yaml`) and `Secure` cookie flag |
| `ACCESS_ALLOW_IPS`, `ACCESS_DENY_IPS` | *(empty)* | Optional comma-separated IP/CIDR allowlist and blocklist (returns `404` on block) |
| `ACCESS_ALLOW_COUNTRIES`, `ACCESS_DENY_COUNTRIES` | *(empty)* | Optional comma-separated 2-letter ISO country codes (e.g. `US,CA`) |
| `ACCESS_TRUSTED_PROXIES`, `ACCESS_IP_HEADER`, `ACCESS_COUNTRY_HEADER` | *(empty)*, `CF-Connecting-IP`, `CF-IPCountry` | Proxy CIDRs trusted to supply forwarded client IP and country headers |

---

## Privacy & Security

- **LAN-only or remote hosting:** Keep FrameFeed entirely inside your home network with zero ports forwarded, or expose the read-only web container behind HTTPS (Cloudflare Tunnel, reverse proxy, or WireGuard/Tailscale) for parents and grandparents.
- **IP & country allowlist / blocklist:** For remote deployments, restrict frame and admin access to approved home CIDRs or ISO countries (`ACCESS_ALLOW_IPS`, `ACCESS_DENY_IPS`, `ACCESS_ALLOW_COUNTRIES`, `ACCESS_DENY_COUNTRIES`)—denied callers receive a stealth `404`. Forwarded IP/country headers are **only** trusted from `ACCESS_TRUSTED_PROXIES` to prevent header spoofing, and edits in `/admin/` include a self-lockout guard. Enforce the exact same rules on static `/<secret>/...` routes via Nginx `auth_request` (`GET /admin/api/access-check`) or generate a native zero-hop Nginx config with `framefeed --render-nginx-access`.
- Treat the `/<secret>/` frame URL like a password—anyone with it can view the currently rendered slide. Rotating `secrets/frame_path` purges the previous path on the next scan.
- Back up `.env`, `secrets/`, and `data/state/` privately; keep originals and ML caches out of public repos and outside the web root.
- Read [SECURITY.md](SECURITY.md) for the threat model and reporting guidance.

---

## Documentation

- [Unraid Walkthrough](docs/unraid.md)
- [reTerminal E1004 Guide](docs/reterminal-e1004.md)
- [Apple Shared Albums & Privacy](docs/apple-shared-albums.md)
- [CLIP Diptych Themes](docs/diptych-themes.md)
- [Architecture & State Layout](docs/architecture.md)
- [Advanced CV Benchmark](docs/advanced-cv-benchmark.md)

---

## Development

Requires Python 3.11+.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
ruff check .
pytest
```

Run `framefeed --once` to execute a single worker pass against local test paths. See [CONTRIBUTING.md](CONTRIBUTING.md) before opening an issue or pull request, and always use public or synthetic images in reproductions.

## License & Attributions

FrameFeed is licensed under [Apache 2.0](LICENSE). The bundled YuNet face model is MIT-licensed and the bundled Cormorant Garamond font is SIL Open Font License 1.1-licensed; both are attributed in [NOTICE](NOTICE). Optional models follow their own upstream licenses.
