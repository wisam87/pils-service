"""OCR engine behind a small interface. The only module that imports tesserocr."""

from __future__ import annotations

import os
import queue
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterator, Protocol

import numpy as np

# Must be set before Tesseract starts: workers already use one core each.
os.environ.setdefault("OMP_THREAD_LIMIT", "1")

from tesserocr import RIL, PyTessBaseAPI, iterate_level  # noqa: E402


@dataclass(frozen=True, slots=True)
class Word:
    text: str
    left: int
    top: int
    right: int
    bottom: int
    conf: float  # 0.0 - 1.0
    line: int  # index into OcrResult.lines

    @property
    def y_center(self) -> float:
        return (self.top + self.bottom) / 2


@dataclass(slots=True)
class OcrResult:
    words: list[Word] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    width: int = 0
    height: int = 0

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


class OcrEngine(Protocol):
    def recognize(self, image: np.ndarray, psm: int | None = None) -> OcrResult: ...

    def recognize_line(self, image: np.ndarray, whitelist: str | None = None) -> tuple[str, float]: ...


class TesseractEngine:
    """One Tesseract instance. Not thread-safe: use through TesseractPool."""

    def __init__(self, tessdata: str, langs: str = "eng", psm: int = 6) -> None:
        self._psm = psm
        self._api = PyTessBaseAPI(path=tessdata, lang=langs, psm=psm)

    def _set_image(self, image: np.ndarray) -> None:
        height, width = image.shape
        self._api.SetImageBytes(np.ascontiguousarray(image).tobytes(), width, height, 1, width)
        self._api.SetSourceResolution(300)

    def recognize(self, image: np.ndarray, psm: int | None = None) -> OcrResult:
        api = self._api
        api.SetPageSegMode(self._psm if psm is None else psm)
        self._set_image(image)
        api.Recognize()

        result = OcrResult(width=image.shape[1], height=image.shape[0])
        line_words: list[str] = []
        iterator = api.GetIterator()
        if iterator is not None:
            for item in iterate_level(iterator, RIL.WORD):
                try:
                    text = item.GetUTF8Text(RIL.WORD)
                except RuntimeError:  # tesserocr raises when the page has no text
                    continue
                if not text or not text.strip():
                    continue
                if item.IsAtBeginningOf(RIL.TEXTLINE) and line_words:
                    result.lines.append(" ".join(line_words))
                    line_words = []
                left, top, right, bottom = item.BoundingBox(RIL.WORD)
                result.words.append(
                    Word(
                        text=text.strip(),
                        left=left,
                        top=top,
                        right=right,
                        bottom=bottom,
                        conf=item.Confidence(RIL.WORD) / 100.0,
                        line=len(result.lines),
                    )
                )
                line_words.append(text.strip())
        if line_words:
            result.lines.append(" ".join(line_words))
        api.Clear()
        return result

    def recognize_line(self, image: np.ndarray, whitelist: str | None = None) -> tuple[str, float]:
        """OCR a crop holding a single text line. Returns (text, confidence)."""
        api = self._api
        api.SetPageSegMode(7)
        api.SetVariable("tessedit_char_whitelist", whitelist or "")
        try:
            self._set_image(image)
            text = api.GetUTF8Text().strip()
            conf = api.MeanTextConf() / 100.0
        finally:
            api.SetVariable("tessedit_char_whitelist", "")
            api.Clear()
        return text, conf

    def close(self) -> None:
        self._api.End()


class TesseractPool:
    """A fixed set of engines, loaded once and handed out one per request."""

    def __init__(self, tessdata: str, langs: str = "eng", psm: int = 6, size: int = 2) -> None:
        self._engines: queue.Queue[TesseractEngine] = queue.Queue()
        self.size = size
        for _ in range(size):
            self._engines.put(TesseractEngine(tessdata, langs, psm))

    @contextmanager
    def engine(self) -> Iterator[TesseractEngine]:
        engine = self._engines.get()
        try:
            yield engine
        finally:
            self._engines.put(engine)

    def close(self) -> None:
        while not self._engines.empty():
            self._engines.get_nowait().close()
