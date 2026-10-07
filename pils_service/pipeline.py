"""The scan pipeline: decode, preprocess, OCR, detect, parse, validate."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

import numpy as np

from pils_service import parsers, preprocess  # noqa: F401  (importing parsers registers the formats)
from pils_service.config import Settings
from pils_service.ocr import TesseractPool, Word
from pils_service.parsers.base import REQUIRED_FIELDS, ParseContext, all_parsers

_DETECT_THRESHOLD = 0.5
_MIN_WORDS = 5
_CROP_PADDING = 10


class ScanError(Exception):
    def __init__(self, code: str, message: str, status: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass(slots=True)
class ScanOutcome:
    format: str
    needs_review: bool
    data: dict[str, str | None]
    field_confidence: dict[str, float]
    warnings: list[str]
    raw_text: str
    timing_ms: dict[str, int] = field(default_factory=dict)


def check_image_bytes(data: bytes, settings: Settings) -> str:
    """Validate size and real content type. Returns the image type."""
    if not data:
        raise ScanError("invalid_request", "The image is empty.", 400)
    if len(data) > settings.max_image_bytes:
        raise ScanError(
            "image_too_large", f"Image is larger than {settings.max_image_mb} MB.", 413
        )
    kind = preprocess.sniff_type(data)
    if kind is None:
        raise ScanError("unsupported_image_type", "Image must be JPEG, PNG or WebP.", 415)
    return kind


def run(
    data: bytes,
    pool: TesseractPool,
    settings: Settings,
    *,
    format_hint: str | None = None,
    now: datetime | None = None,
    timing: dict[str, int] | None = None,
    debug_dir: Path | None = None,
) -> ScanOutcome:
    """Run one image through the pipeline. Raises ScanError for expected failures.

    `timing` is filled as stages complete, so it is usable even when a stage fails.
    """
    timing = {} if timing is None else timing
    registry = all_parsers()
    if format_hint is not None and format_hint not in registry:
        raise ScanError(
            "invalid_request",
            f"Unknown format_hint. Supported: {', '.join(sorted(registry))}.",
            400,
        )
    check_image_bytes(data, settings)

    started = time.perf_counter()
    try:
        gray = preprocess.decode(data)
    except preprocess.UnreadableImage:
        raise ScanError("unreadable_image", "Image could not be decoded.", 422) from None
    image = preprocess.prepare(gray, settings.target_width)
    separators = preprocess.find_separators(image)
    timing["preprocess"] = _ms(started)

    with pool.engine() as engine:
        started = time.perf_counter()
        ocr = engine.recognize(image)
        timing["ocr"] = _ms(started)

        if debug_dir is not None:
            _save_debug(debug_dir, image, separators)
        if len(ocr.words) < _MIN_WORDS:
            raise ScanError("unreadable_image", "Almost no text could be read from the image.", 422)

        started = time.perf_counter()
        if format_hint is not None:
            parser = registry[format_hint]
        else:
            score, parser = max(
                ((p.detect(ocr), p) for p in registry.values()), key=lambda pair: pair[0]
            )
            if score < _DETECT_THRESHOLD:
                timing["parse"] = _ms(started)
                raise ScanError(
                    "unknown_format", "Receipt did not match any supported bank format.", 422
                )

        def reread(words: Sequence[Word], whitelist: str) -> tuple[str, float]:
            top = max(0, min(w.top for w in words) - _CROP_PADDING)
            bottom = min(image.shape[0], max(w.bottom for w in words) + _CROP_PADDING)
            left = max(0, min(w.left for w in words) - _CROP_PADDING)
            right = min(image.shape[1], max(w.right for w in words) + _CROP_PADDING)
            return engine.recognize_line(image[top:bottom, left:right], whitelist)

        parsed = parser.parse(
            ParseContext(
                ocr=ocr,
                image=image,
                separators=separators,
                now=now or datetime.now(timezone.utc),
                max_age_days=settings.max_receipt_age_days,
                reread=reread,
            )
        )

    warnings = list(parsed.warnings)
    needs_review = parsed.needs_review
    for name in REQUIRED_FIELDS:
        if parsed.fields[name] is None:
            needs_review = True
            if not any(w.startswith(f"{name}:") for w in warnings):
                warnings.append(f"{name}: could not be read")
        elif parsed.confidence.get(name, 1.0) < settings.confidence_threshold:
            needs_review = True
            warnings.append(f"{name}: confidence below threshold")
    timing["parse"] = _ms(started)

    return ScanOutcome(
        format=parser.name,
        needs_review=needs_review,
        data=parsed.fields,
        field_confidence=parsed.confidence,
        warnings=warnings,
        raw_text=ocr.text,
        timing_ms=timing,
    )


def _ms(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


def _save_debug(directory: Path, image: np.ndarray, separators: list[int]) -> None:
    import cv2

    directory.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(directory / "preprocessed.png"), image)
    marked = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    for y in separators:
        cv2.line(marked, (0, y), (image.shape[1], y), (0, 0, 255), 2)
    cv2.imwrite(str(directory / "separators.png"), marked)
