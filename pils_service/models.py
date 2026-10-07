"""Request and response shapes."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict
from ulid import ULID

from pils_service.pipeline import ScanOutcome


class ScanUrlRequest(BaseModel):
    """JSON body of POST /scan."""

    model_config = ConfigDict(extra="forbid")

    image_url: str
    format_hint: str | None = None
    include_raw_text: bool = False


def new_scan_id() -> str:
    return str(ULID())


def success_body(scan_id: str, outcome: ScanOutcome, include_raw_text: bool = False) -> dict[str, Any]:
    body: dict[str, Any] = {
        "success": True,
        "scan_id": scan_id,
        "format": outcome.format,
        "needs_review": outcome.needs_review,
        "data": outcome.data,
        "field_confidence": outcome.field_confidence,
        "warnings": outcome.warnings,
        "timing_ms": outcome.timing_ms,
    }
    if include_raw_text:
        body["raw_text"] = outcome.raw_text
    return body


def error_body(scan_id: str, code: str, message: str) -> dict[str, Any]:
    return {"success": False, "scan_id": scan_id, "error": {"code": code, "message": message}}
