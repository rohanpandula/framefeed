"""Identify narrow white mats already present in an image."""

import numpy as np
from PIL import Image

Box = tuple[int, int, int, int]


def white_matte_box(image: Image.Image) -> Box:
    """Return the content box of a photo with a narrow, even white border."""
    sample = (
        image.copy()
        if max(image.size) <= 640
        else image.resize(
            tuple(max(1, round(side * 640 / max(image.size))) for side in image.size),
            Image.Resampling.BOX,
        )
    )
    pixels = np.asarray(sample)
    white = (pixels.min(axis=2) >= 242) & (np.ptp(pixels, axis=2) <= 10)

    def bands(lines: np.ndarray) -> tuple[int, int]:
        nearly_white = lines.mean(axis=1) >= 0.995

        def depth(edge: np.ndarray) -> int:
            changes = np.flatnonzero(~edge)
            return int(changes[0]) if changes.size else len(edge)

        start, end = depth(nearly_white), depth(nearly_white[::-1])
        if not 2 <= min(start, end) <= max(start, end) <= len(lines) * 0.08:
            return 0, 0
        if abs(start - end) > max(2, min(start, end) * 0.25):
            return 0, 0
        # A matte has a visible transition to photo content at both edges.
        if (
            min(
                1 - lines[start : start + 3].mean(),
                1 - lines[-end - 3 : -end].mean(),
            )
            < 0.22
        ):
            return 0, 0
        return start, end

    left, right = bands(white.T)
    top, bottom = bands(white)
    x, y = image.width / sample.width, image.height / sample.height
    # Cross the JPEG transition by one sampled pixel, including for antialiased mats.
    return (
        round((left + 1) * x) if left else 0,
        round((top + 1) * y) if top else 0,
        image.width - (round((right + 1) * x) if right else 0),
        image.height - (round((bottom + 1) * y) if bottom else 0),
    )


def trim_white_matte(image: Image.Image) -> Image.Image:
    box = white_matte_box(image)
    return image if box == (0, 0, *image.size) else image.crop(box)
