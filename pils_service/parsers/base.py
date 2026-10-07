"""Parser interface, registry and layout helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Protocol, Sequence

import numpy as np

from pils_service.ocr import OcrResult, Word

# Every parser returns these keys; unread fields stay None.
FIELDS = (
    "amount",
    "currency",
    "transaction_date",
    "transaction_time",
    "reference_number",
    "sender_name",
    "recipient_name",
    "recipient_account",
    "recipient_bank",
    "status",
    "remarks",
)
REQUIRED_FIELDS = ("amount", "transaction_date", "reference_number")


@dataclass(slots=True)
class ParseResult:
    fields: dict[str, str | None] = field(default_factory=lambda: dict.fromkeys(FIELDS))
    confidence: dict[str, float] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    needs_review: bool = False

    def set(self, name: str, value: str | None, conf: float | None = None) -> None:
        self.fields[name] = value
        if value is not None and conf is not None:
            self.confidence[name] = round(conf, 2)

    def reject(self, name: str, reason: str) -> None:
        """A field was present but failed validation: null, warn, flag for review."""
        self.fields[name] = None
        self.confidence.pop(name, None)
        self.warnings.append(f"{name}: {reason}")
        self.needs_review = True


@dataclass(slots=True)
class ParseContext:
    ocr: OcrResult
    image: np.ndarray
    separators: list[int]
    now: datetime
    max_age_days: int
    # Second pass over a crop around the given words: (words, whitelist) -> (text, conf)
    reread: Callable[[Sequence[Word], str], tuple[str, float]]


class Parser(Protocol):
    name: str

    def detect(self, ocr: OcrResult) -> float:
        """Score from 0 to 1 that this receipt is the parser's format."""
        ...

    def parse(self, ctx: ParseContext) -> ParseResult: ...


_REGISTRY: dict[str, Parser] = {}


def register(cls: type) -> type:
    """Class decorator: adds an instance of the parser to the registry."""
    parser = cls()
    _REGISTRY[parser.name] = parser
    return cls


def all_parsers() -> dict[str, Parser]:
    return _REGISTRY


# --- layout helpers -------------------------------------------------------


def group_lines(words: Sequence[Word]) -> list[list[Word]]:
    """Group words into visual lines by vertical position, each sorted left to right."""
    lines: list[list[Word]] = []
    for word in sorted(words, key=lambda w: w.y_center):
        if lines:
            last = lines[-1]
            center = sum(w.y_center for w in last) / len(last)
            height = max(w.bottom - w.top for w in last)
            if abs(word.y_center - center) <= 0.6 * height:
                last.append(word)
                continue
        lines.append([word])
    for line in lines:
        line.sort(key=lambda w: w.left)
    return lines


def join(words: Sequence[Word]) -> str:
    return " ".join(w.text for w in words)


def min_conf(words: Sequence[Word]) -> float:
    return min(w.conf for w in words)
