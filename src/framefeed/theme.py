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
        self.vectors: dict[str, np.ndarray] = {}

    def load(self, rotation: int) -> dict[str, np.ndarray]:
        try:
            stamp = self.path.stat().st_mtime_ns
            if stamp != self.stamp:
                with np.load(self.path, allow_pickle=False) as data:
                    self.rotation = int(data["rotation"])
                    self.vectors = dict(zip(data["keys"], data["vectors"], strict=True))
                self.stamp = stamp
        except (OSError, ValueError, KeyError):
            return {}
        return self.vectors if self.rotation == rotation else {}
