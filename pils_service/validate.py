"""Field normalisation and validation shared by all parsers.

Every function returns None rather than a guess when the text does not validate.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

MALDIVES_TZ = ZoneInfo("Indian/Maldives")

# Common OCR confusions. Applied only to fields that must be numeric.
_DIGIT_FIX = str.maketrans({"O": "0", "o": "0", "I": "1", "l": "1", "S": "5", "B": "8"})

_AMOUNT_RE = re.compile(r"^(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}$")
_DATETIME_RE = re.compile(r"(\d{2})\s*/\s*(\d{2})\s*/\s*(\d{4})(?:\s+(\d{1,2})\s*[:.]\s*(\d{2}))?")


def fix_digits(text: str) -> str:
    """Remove spaces and correct letter-for-digit misreads."""
    return re.sub(r"\s+", "", text).translate(_DIGIT_FIX)


def normalize_amount(text: str) -> str | None:
    """'1,234.50' -> '1234.50'. Requires exactly two decimals and a value above zero."""
    candidate = fix_digits(text)
    if not _AMOUNT_RE.match(candidate):
        return None
    try:
        value = Decimal(candidate.replace(",", ""))
    except InvalidOperation:
        return None
    if value <= 0:
        return None
    return f"{value:.2f}"


def normalize_account(text: str, lengths: frozenset[int]) -> str | None:
    candidate = fix_digits(text)
    if candidate.isdigit() and len(candidate) in lengths:
        return candidate
    return None


def parse_datetime(
    text: str, now: datetime, max_age_days: int
) -> tuple[str | None, str | None, str | None]:
    """Parse 'DD/MM/YYYY HH:MM'. Returns (date, time, error).

    The date must be a real calendar date, not in the future and not older than
    max_age_days. Time is None when the text has none.
    """
    match = _DATETIME_RE.search(text)
    if not match:
        return None, None, "not a recognised date"
    day, month, year, hour, minute = match.groups()
    try:
        parsed = date(int(year), int(month), int(day))
    except ValueError:
        return None, None, "not a real calendar date"
    today = now.astimezone(MALDIVES_TZ).date()
    if parsed > today:
        return None, None, "date is in the future"
    if parsed < today - timedelta(days=max_age_days):
        return None, None, f"date is older than {max_age_days} days"
    time_text = None
    if hour is not None and int(hour) < 24 and int(minute) < 60:
        time_text = f"{int(hour):02d}:{minute}:00"
    return parsed.isoformat(), time_text, None
