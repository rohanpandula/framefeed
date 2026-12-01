"""Index upright album photos using a local OpenVINO CLIP image encoder."""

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


class ImageEncoder:
    def __init__(self) -> None:
        import openvino as ov

        config = json.loads((MODEL / "preprocess_cfg.json").read_text())
        self.size = config["size"][0]
        self.mean = np.asarray(config["mean"], dtype=np.float32)
        self.std = np.asarray(config["std"], dtype=np.float32)
        core = ov.Core()
        graph = core.read_model(MODEL / "model.onnx")
        try:
            self.model = core.compile_model(graph, "GPU", {"INFERENCE_PRECISION_HINT": "f16"})
        except RuntimeError:
            self.model = core.compile_model(graph, "CPU", {"INFERENCE_NUM_THREADS": 2})
        print("Diptych theme encoder running on", self.model.get_property("EXECUTION_DEVICES"))

    def encode(self, image: Image.Image) -> np.ndarray:
        image = ImageOps.fit(image, (self.size, self.size), method=Image.Resampling.BICUBIC)
        pixels = np.asarray(image, dtype=np.float32) / 255
        tensor = ((pixels - self.mean) / self.std).transpose(2, 0, 1)[None]
        feature = self.model([tensor])[self.model.output(0)][0]
        return feature / np.linalg.norm(feature)


def save_index(path: Path, rotation: int, vectors: dict[str, np.ndarray]) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            np.savez(file, keys=list(vectors), vectors=list(vectors.values()), rotation=rotation)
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
    count = 0
    for _, path, key in sorted(candidates, reverse=True):
        if key in vectors or key in skipped:
            continue
        try:
            with Image.open(path) as original:
                original.draft("RGB", (448, 448))
                image = ImageOps.exif_transpose(original)
                if rotation:
                    image = image.rotate(-rotation, expand=True)
                if image.width > image.height:
                    skipped.add(key)
                    continue
                image.thumbnail((640, 640))
                image = trim_white_matte(image.convert("RGB"))
        except (OSError, Image.DecompressionBombError, ValueError):
            skipped.add(key)
            continue
        vector = encoder.encode(image)
        if np.isfinite(vector).all():
            vectors[key] = vector
            count += 1
            if count % 32 == 0:
                save_index(index, rotation, vectors)
    if count or removed:
        save_index(index, rotation, vectors)
        print(f"Indexed {count} new diptych themes ({len(vectors)} active)")


def main() -> None:
    register_heif_opener()
    index = Path("/state") / INDEX_NAME
    rotation = int(os.environ.get("FRAME_ROTATION", "0"))
    vectors = ThemeIndex(index).load(rotation)
    encoder = ImageEncoder()
    skipped: set[str] = set()
    while True:
        scan(encoder, index, rotation, vectors, skipped)
        time.sleep(45)


if __name__ == "__main__":
    main()
