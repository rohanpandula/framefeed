"""Read the local image embedding index for diptych matching."""

import hashlib
from pathlib import Path

import numpy as np

INDEX_NAME = "diptych-themes.npz"
INDEX_DIR = "diptych-cache"


def theme_key(relative: str, mtime: float) -> str:
    return hashlib.sha256(f"{relative}\0{mtime}".encode("utf-8", "surrogateescape")).hexdigest()


class ThemeIndex:
    def __init__(self, path: Path):
        self.path = path
        self.stamp: int | None = None
        self.rotation: int | None = None
        self.model_signature: str | None = None
        self.vectors: dict[str, np.ndarray] = {}

    def load(
        self, rotation: int, *, model_signature: str | None = None
    ) -> dict[str, np.ndarray]:
        try:
            stamp = self.path.stat().st_mtime_ns
            if stamp != self.stamp:
                with np.load(self.path, allow_pickle=False) as data:
                    self.rotation = int(data["rotation"])
                    raw_sig = data.get("model_signature")
                    self.model_signature = str(raw_sig.item()) if raw_sig is not None else ""
                    keys = data["keys"]
                    vectors = data["vectors"]
                    if vectors.ndim != 2 and len(keys) > 0:
                        self.vectors = {}
                    else:
                        self.vectors = dict(zip(keys, vectors, strict=True))
                self.stamp = stamp
        except (OSError, ValueError, KeyError):
            return {}
        if self.rotation != rotation:
            return {}
        if model_signature is not None and self.model_signature != model_signature:
            return {}
        return self.vectors
