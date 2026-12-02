# FrameFeed

[![CI](https://github.com/rohanpandula/framefeed/actions/workflows/ci.yml/badge.svg)](https://github.com/rohanpandula/framefeed/actions/workflows/ci.yml)
[![Latest release](https://img.shields.io/github/v/release/rohanpandula/framefeed)](https://github.com/rohanpandula/framefeed/releases)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

**A self-hosted family photo slideshow for e-paper and LCD frames.**

FrameFeed renders photos from a local folder or an optional Apple Shared Album to
fit your screen. A new arrival gets the spotlight as soon as the worker discovers
it. The rest of the time, a weighted shuffle brings recent photos around more often while
keeping older favorites in rotation. The display opens a lightweight web page
with the rendered slide. Your originals stay with the source you set up.

I built FrameFeed for a reTerminal E1004 so family photos could appear on my
parents’ frame without asking them to sign in or learn a new app.

## Get a photo on screen

You need Docker with Compose v2, a machine the display can reach, and at least
one JPEG, PNG, HEIC, HEIF, or WebP image. The default setup runs on the CPU.

1. Clone the repo and initialize it.

   ```bash
   git clone https://github.com/rohanpandula/framefeed.git
   cd framefeed
   ./scripts/init.sh
   ```

2. Put a photo in `data/photos`, or set `PHOTO_DIR_HOST` in `.env` to an existing
   folder. On Linux, set `PUID` and `PGID` to the owner of `data/` and `secrets/`
   if they differ from the default `1000:1000`. For Unraid, use the [Unraid walkthrough](docs/unraid.md).

3. Build and start the source checkout.

   ```bash
   docker compose up -d --build
   ```

4. Open the private URL printed by `init.sh`. Replace `YOUR-SERVER-IP` with the
   server’s LAN address. If the page returns `404`, give the worker time to render
   its first image and check `docker compose logs --tail=50 worker`.

## Set up your display

### Seeed Studio reTerminal E1004

The default output is `1600 × 1200` for landscape. In SenseCraft HMI, create a
Web widget, select **Live iframe**, set the preview dimensions to `1600 × 1200`,
and enter your frame URL. A portrait preset and the complete workflow are in
[the reTerminal guide](docs/reterminal-e1004.md).

### 1080p LCD or Android frame

Set the output size to the physical screen and point your kiosk browser at
`/<your-secret>/kiosk.html`. The kiosk page polls `current.json` every 30 seconds,
preloads each new slide without flashing, checks in from Android WebViews when the
admin API is enabled, and automatically reloads itself when a newer kiosk frontend
bundle is deployed. A five-minute rotation works well for an LCD. For a
`1920 × 1080` screen, edit `.env`.

```dotenv
FRAME_WIDTH=1920
FRAME_HEIGHT=1080
ROTATION_SECONDS=300
NEW_PHOTO_HOLD_SECONDS=300
SCAN_INTERVAL_SECONDS=60
FRAME_DIPTYCH_ENABLED=1
FRAME_TRIM_WHITE_MATTE=1
```

Run `docker compose up -d` to apply the new settings. The worker picks slides on
its scan cycle, and the kiosk viewer picks up both new slides and frontend bundle
updates automatically.

## Photo sources and rotation

**Local folder.** FrameFeed scans the folder and its subfolders. It records the
first time it sees each file and falls back to EXIF `DateTimeOriginal` for recency
weighting when no Shared Album manifest is present, so existing archives weight
recent captures higher while adding an old photo still gives it a fresh boost.
Multi-photo upload drops enter a bounded spotlight queue (up to 12 new photos) so
each arrival gets its own solo turn before regular rotation resumes. The default
spotlight lasts 65 minutes, and regular rotation uses one-hour slots while
avoiding the last 24 primary picks when there are enough photos. The selection
stays stable within a slot.

**Apple Shared Album.** Turn on **Public Website** for the album in Apple Photos,
then put the resulting `icloud.com/sharedalbum` URL in
`secrets/icloud_shared_album_url`. The worker mirrors the album into its photo
folder, so that folder must be writable. The public link grants access to the
album. See [Apple Shared Albums and privacy](docs/apple-shared-albums.md) for
setup, sync timing, and what happens when a photo is removed.

## Cropping, borders, and diptychs

| Feature | What happens on the display |
| --- | --- |
| **Face-aware crop** | The bundled YuNet model finds faces. FrameFeed fills the display when the crop keeps them in view. When a crop would cut too much, it shows the whole picture over a dim, blurred background. |
| **White-border trim** | `FRAME_TRIM_WHITE_MATTE=1` removes narrow, even white margins already inside the photo. FrameFeed checks whether the result can safely fill the screen and leaves the original file intact. |
| **Diptychs** | `FRAME_DIPTYCH_ENABLED=1` lets a landscape frame pair portrait or square photos in regular rotation (capped at half of the last 12 regular slides so solo photos keep breathing). New uploads stay solo. |
| **Age captions & then-and-now** | Set `FRAME_DIPTYCH_BIRTH_DATE` to a private `YYYY-MM-DD` date in `.env`. EXIF capture dates print understated age captions (completed weeks under one month, then half-month steps) and, when paired with the CLIP theme index, surface an occasional early-vs-recent comparison (~once per 12 slots). Disable individually with `FRAME_DIPTYCH_AGE_CAPTIONS=0` or `FRAME_THEN_AND_NOW_ENABLED=0`. |
| **Optional control panel** | Configure `secrets/admin_password` (or `ADMIN_API_TOKEN_FILE` / `ADMIN_LAN_BYPASS`) to enable the built-in admin panel on `ADMIN_PORT` (`9120`), with live display check-in status, settings overrides, photo source switching, and per-photo manual crop save/reset. |

The slideshow still picks the primary photo, including a new upload during its
spotlight. Diptych matching only chooses its companion during regular rotation,
and then-and-now pairs count toward the 6-of-12 diptych cap.

### Match subjects and settings with CLIP

The optional theme index helps FrameFeed find photos with similar subjects and
settings as well as similar colors. The indexer uses OpenVINO, scans in the
background, and stores its results locally. CPU indexing works by default. An
Intel GPU can speed up the initial scan.

1. Set `FRAME_DIPTYCH_ENABLED=1` and add the visual encoder files. Use an existing
   Immich `ViT-B-32__openai/visual` cache by pointing `FRAME_DIPTYCH_MODEL_DIR` at
   it, or download the two files below. The model is about 352 MB.

   ```bash
   mkdir -p models/clip-visual
   model_url=https://huggingface.co/immich-app/ViT-B-32__openai/resolve/a857c8de2c07bbcfa6646adfcf31b798845afa1e/visual
   curl -fL "$model_url/model.onnx" -o models/clip-visual/model.onnx
   curl -fL "$model_url/preprocess_cfg.json" -o models/clip-visual/preprocess_cfg.json
   ```

2. Run `./scripts/init.sh` again if you’re upgrading an older checkout, then start
   FrameFeed with the theme indexer.

   ```bash
   docker compose -f compose.yaml -f compose.themes.yaml up -d --build
   docker compose -f compose.yaml -f compose.themes.yaml logs -f themes
   ```

The logs show the inference device and number of indexed photos. Palette and
framing matching work while the index builds. For GPU setup and the private cache
layout, see [the theme indexing guide](docs/diptych-themes.md).

### Other computer vision options

`FACE_DETECTOR=immich` uses a private Immich machine-learning endpoint for face
boxes. Set `FACE_ANALYSIS_URL` to that endpoint and leave `FACE_MODEL=buffalo_l`
unless your endpoint uses a different supported face model.

The repository also includes an experimental foreground-person detector and
crop evaluator. The [Advanced CV benchmark](docs/advanced-cv-benchmark.md)
compares NVIDIA CUDA and Intel OpenVINO for that separate pipeline.

## Settings at a glance

| Setting | Compose default |
| --- | --- |
| Display size and rotation | `1600 × 1200`, `0°` |
| Regular rotation and new-photo spotlight | `3600` and `3900` seconds |
| Folder scan and Shared Album sync | `300` and `900` seconds |
| Face detector and safety margin | `yunet`, `0.75` |
| Diptychs and white-border trim | Off |
| Age captions and then-and-now | Enabled when `FRAME_DIPTYCH_BIRTH_DATE` is set |
| Admin control panel | Disabled (until credentials or LAN bypass are configured) |

See [`.env.example`](.env.example) for environment variables and
[the architecture guide](docs/architecture.md) for state and rendering details.
After changing `.env`, apply it with `docker compose up -d` and include the theme
override if you use it.

## Keep the frame private

- The frame URL is a bearer link. Treat it like a password. Anyone who gets it
  can view the rendered photos while they are available.
- For a display outside your LAN, use a private network or an authenticated
  HTTPS reverse proxy. Make sure the display can refresh through that connection.
- Back up `.env`, `secrets/`, and `data/state/` privately. The web container only
  receives the rendered site. Keep originals and caches outside the web root.

See [SECURITY.md](SECURITY.md) for the threat model and reporting instructions.

## Develop or contribute

Use Python 3.11 or later.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
ruff check .
pytest
```

Run `framefeed --once` for one worker pass with test paths set through the
environment. A failed photo or source refresh leaves the last good frame
available. For support, start with [the troubleshooting commands in the Unraid guide](docs/unraid.md#useful-checks).
See [CONTRIBUTING.md](CONTRIBUTING.md) before opening an issue or PR. Use public or
synthetic images when sharing a reproduction.

FrameFeed is licensed under [Apache 2.0](LICENSE). The bundled YuNet model is
MIT-licensed and the bundled Cormorant Garamond font is SIL OFL 1.1-licensed;
both are attributed in [NOTICE](NOTICE). Optional models have their own upstream
terms.
