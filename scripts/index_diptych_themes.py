"""Index upright album photos using a local OpenVINO CLIP/SigLIP image encoder."""

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps
from pillow_heif import register_heif_opener

from framefeed.matte import trim_white_matte
from framefeed.theme import INDEX_NAME, ThemeIndex, theme_key

PHOTOS = Path("/photos")
MODEL = Path("/model")
IMAGE_EXTENSIONS = {".heic", ".heif", ".jpeg", ".jpg", ".png", ".webp"}

_INTERPOLATIONS = {
    "bicubic": Image.Resampling.BICUBIC,
    "bilinear": Image.Resampling.BILINEAR,
    "nearest": Image.Resampling.NEAREST,
    "lanczos": Image.Resampling.LANCZOS,
}


def compute_model_signature(model_dir: Path) -> str:
    """Build a fast fingerprint from preprocess config and ONNX file metadata/edges."""
    hasher = hashlib.sha256()
    cfg_path = model_dir / "preprocess_cfg.json"
    onnx_path = model_dir / "model.onnx"
    hasher.update(cfg_path.read_bytes())
    stat = onnx_path.stat()
    hasher.update(f"\0{stat.st_size}\0".encode())
    with onnx_path.open("rb") as handle:
        hasher.update(handle.read(65536))
        if stat.st_size > 65536:
            handle.seek(max(0, stat.st_size - 65536))
            hasher.update(handle.read(65536))
    return hasher.hexdigest()[:16]


def preprocess_image(image: Image.Image, config: dict) -> np.ndarray:
    """Resize and normalize a PIL image according to OpenCLIP preprocess_cfg.json."""
    raw_size = config["size"]
    if isinstance(raw_size, int):
        width = height = raw_size
    elif len(raw_size) == 1:
        width = height = int(raw_size[0])
    else:
        height, width = int(raw_size[0]), int(raw_size[1])

    interpolation = _INTERPOLATIONS.get(
        str(config.get("interpolation", "bicubic")).lower(),
        Image.Resampling.BICUBIC,
    )
    resize_mode = str(config.get("resize_mode", "shortest")).lower()
    if resize_mode == "squash":
        resized = image.resize((width, height), resample=interpolation)
    elif resize_mode == "longest":
        fill = int(config.get("fill_color", 0))
        resized = ImageOps.pad(
            image, (width, height), method=interpolation, color=(fill, fill, fill)
        )
    else:
        resized = ImageOps.fit(image, (width, height), method=interpolation)

    mean = np.asarray(config["mean"], dtype=np.float32)
    std = np.asarray(config["std"], dtype=np.float32)
    pixels = np.asarray(resized, dtype=np.float32) / 255.0
    return ((pixels - mean) / std).transpose(2, 0, 1)[None]


class ImageEncoder:
    def __init__(self, model_dir: Path = MODEL, cache_dir: Path | None = None) -> None:
        import openvino as ov

        self.config = json.loads((model_dir / "preprocess_cfg.json").read_text())
        raw_size = self.config["size"]
        self.size = int(raw_size if isinstance(raw_size, int) else max(raw_size))
        self.signature = compute_model_signature(model_dir)

        core = ov.Core()
        graph = core.read_model(model_dir / "model.onnx")
        gpu_props: dict[str, str] = {"INFERENCE_PRECISION_HINT": "f16"}
        if cache_dir is not None:
            cache_dir.mkdir(parents=True, exist_ok=True)
            gpu_props["CACHE_DIR"] = str(cache_dir)
        try:
            self.model = core.compile_model(graph, "GPU", gpu_props)
        except RuntimeError:
            self.model = core.compile_model(graph, "CPU", {"INFERENCE_NUM_THREADS": 2})
        resize_mode = self.config.get("resize_mode", "shortest")
        print(
            "Diptych theme encoder running on",
            self.model.get_property("EXECUTION_DEVICES"),
            f"(size={self.size}, resize={resize_mode}, sig={self.signature})",
        )

    def encode(self, image: Image.Image) -> np.ndarray:
        tensor = preprocess_image(image, self.config)
        output = self.model([tensor])[self.model.output(0)]
        feature = np.asarray(output, dtype=np.float32).reshape(-1)
        norm = float(np.linalg.norm(feature))
        return feature / norm if norm > 0 else feature


def save_index(
    path: Path, rotation: int, vectors: dict[str, np.ndarray], model_signature: str
) -> None:
    keys = list(vectors)
    stacked = np.stack(list(vectors.values())) if vectors else np.empty((0, 0), dtype=np.float32)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            np.savez(
                file,
                keys=keys,
                vectors=stacked,
                rotation=rotation,
                model_signature=model_signature,
            )
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def scan(
    encoder: ImageEncoder,
    index: Path,
    rotation: int,
    vectors: dict[str, np.ndarray],
    skipped: set[str],
) -> None:
    candidates = []
    for path in PHOTOS.rglob("*"):
        if path.suffix.lower() in IMAGE_EXTENSIONS and ".removed" not in path.parts:
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            candidates.append((mtime, path, theme_key(path.relative_to(PHOTOS).as_posix(), mtime)))
    active = {key for _, _, key in candidates}
    skipped.intersection_update(active)
    removed = vectors.keys() - active
    for key in removed:
        del vectors[key]
    draft_side = max(448, encoder.size * 2)
    thumb_side = max(640, encoder.size * 2)
    started = time.monotonic()
    count = 0
    for _, path, key in sorted(candidates, reverse=True):
        if key in vectors or key in skipped:
            continue
        try:
            with Image.open(path) as original:
                original.draft("RGB", (draft_side, draft_side))
                image = ImageOps.exif_transpose(original)
                if rotation:
                    image = image.rotate(-rotation, expand=True)
                if image.width > image.height:
                    skipped.add(key)
                    continue
                image.thumbnail((thumb_side, thumb_side))
                image = trim_white_matte(image.convert("RGB"))
        except (OSError, Image.DecompressionBombError, ValueError):
            skipped.add(key)
            continue
        vector = encoder.encode(image)
        if np.isfinite(vector).all():
            vectors[key] = vector
            count += 1
            if count % 32 == 0:
                save_index(index, rotation, vectors, encoder.signature)
    if count or removed:
        save_index(index, rotation, vectors, encoder.signature)
        elapsed = time.monotonic() - started
        print(f"Indexed {count} new diptych themes ({len(vectors)} active) in {elapsed:.1f}s")


def main() -> None:
    register_heif_opener()
    state_dir = Path("/state")
    index = state_dir / INDEX_NAME
    rotation = int(os.environ.get("FRAME_ROTATION", "0"))
    encoder = ImageEncoder(MODEL, cache_dir=state_dir / "ov-cache")
    vectors = dict(ThemeIndex(index).load(rotation, model_signature=encoder.signature))
    skipped: set[str] = set()
    while True:
        scan(encoder, index, rotation, vectors, skipped)
        time.sleep(45)


if __name__ == "__main__":
    main()
