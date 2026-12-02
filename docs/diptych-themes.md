# Diptych theme indexing

[Set up the optional theme index](../README.md#theme-matched-diptychs--then-and-now-clip--siglip-2-via-openvino)
with any OpenCLIP / SigLIP 2 ONNX visual encoder exported in Immich format
(`model.onnx` + `preprocess_cfg.json`). Recommended models:

- **`ViT-B-16-SigLIP2-256__webli`** (~370 MB) — best CPU-friendly default (5× finer spatial grid than legacy `ViT-B-32__openai`).
- **`ViT-SO400M-16-SigLIP2-384__webli`** (~1.6 GB) — highest visual matching quality when using an Intel GPU or reusing an existing Immich cache (`24×24` patches).
- **`ViT-B-32__openai`** (~352 MB) — supported legacy fallback.

The indexer automatically honors `size`, `mean`, `std`, `interpolation`, and
`resize_mode` (`squash` / `shortest` / `longest`) from `preprocess_cfg.json`,
rebuilds `diptych-themes.npz` cleanly whenever you swap models, and caches compiled
OpenVINO GPU graphs in `data/state/diptych-cache/ov-cache`. The CPU configuration
works on Linux x86-64 or ARM64 Docker hosts, and Intel GPUs are supported on
x86-64 Linux hosts including Unraid.

## Use an Intel GPU

1. Find the Intel render device on your host.

   ```bash
   grep -l '^0x8086$' /sys/class/drm/renderD*/device/vendor
   ```

2. Save the following as a local `compose.intel.yaml`. Replace `renderD128` with
   the device you found. Replace `109` with the number printed by
   `stat -c '%g' /dev/dri/renderD128`, using that same device path.

   ```yaml
   services:
     themes:
       devices:
         - /dev/dri/renderD128:/dev/dri/renderD128
       group_add:
         - "109"
   ```

3. Start the stack with both overrides.

   ```bash
   docker compose -f compose.yaml -f compose.themes.yaml -f compose.intel.yaml up -d --build
   docker compose -f compose.yaml -f compose.themes.yaml -f compose.intel.yaml logs --tail=30 themes
   ```

`GPU.0` in the theme encoder log confirms that OpenVINO is using the GPU. It
falls back to the CPU when GPU compilation fails. The Linux kernel must expose
the Intel render device. See the [OpenVINO Intel graphics setup guide](https://docs.openvino.ai/2025/get-started/install-openvino/configurations/configurations-intel-gpu.html)
for host and driver requirements.

## What’s stored

The indexer has a read-only source and model mount, a writable private cache,
and no network access. It scans upright and square photos every 45 seconds,
indexes new files first, and publishes updates in batches. Its cache at
`data/state/diptych-cache/diptych-themes.npz` contains normalized whole-image
embeddings and hashed photo keys. Keep it private alongside the rest of
`data/state/`. It is used only for finding the next companion photo.

The slideshow continues with palette and framing matching for photos that are
still being indexed. A newly indexed match takes effect when the primary photo
returns on a later rotation.
