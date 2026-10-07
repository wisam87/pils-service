"""Image decoding and preparation for OCR."""

from __future__ import annotations

import cv2
import numpy as np

# Above this width the image is decoded at half size straight away.
_REDUCED_DECODE_WIDTH = 3000


class UnreadableImage(Exception):
    pass


def sniff_type(data: bytes) -> str | None:
    """Image type from the file's magic bytes, or None if unsupported."""
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def decode(data: bytes) -> np.ndarray:
    """Decode image bytes to a grayscale array."""
    buf = np.frombuffer(data, dtype=np.uint8)
    image = cv2.imdecode(buf, cv2.IMREAD_GRAYSCALE)
    if image is None or image.size == 0:
        raise UnreadableImage("image could not be decoded")
    if image.shape[1] > _REDUCED_DECODE_WIDTH:
        image = cv2.imdecode(buf, cv2.IMREAD_REDUCED_GRAYSCALE_2)
    return image


def prepare(gray: np.ndarray, target_width: int) -> np.ndarray:
    """Resize to the target width and make the background light."""
    height, width = gray.shape
    if width != target_width:
        scale = target_width / width
        interpolation = cv2.INTER_CUBIC if scale > 1 else cv2.INTER_AREA
        gray = cv2.resize(
            gray, (target_width, max(1, round(height * scale))), interpolation=interpolation
        )
    # Dark-mode screenshot: Tesseract reads dark text on a light background best.
    if float(np.median(gray)) < 110:
        gray = cv2.bitwise_not(gray)
    return gray


def find_separators(gray: np.ndarray) -> list[int]:
    """Y positions of thin horizontal separator lines on a prepared (light) image.

    A separator is a short run of rows that are uniform across the middle of the
    image and slightly darker than the background.
    """
    height, width = gray.shape
    band = gray[:, int(width * 0.10) : int(width * 0.90)]
    darkest = band.min(axis=1).astype(np.int16)
    lightest = band.max(axis=1).astype(np.int16)
    background = int(np.median(gray))
    candidate = (lightest - darkest <= 12) & (background - lightest >= 4) & (background - darkest <= 70)

    max_thickness = max(8, round(height * 0.006))
    separators: list[int] = []
    ys = np.flatnonzero(candidate)
    if ys.size == 0:
        return separators
    runs = np.split(ys, np.flatnonzero(np.diff(ys) > 1) + 1)
    for run in runs:
        if len(run) <= max_thickness:
            separators.append(int(run[len(run) // 2]))
    return separators
