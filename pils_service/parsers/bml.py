"""Bank of Maldives transfer receipt.

Layout: a large amount and currency at the top, then rows separated by gray
lines. Each row has a label at the left margin and a right-aligned value of one
or more lines, with the label vertically centred on the value.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from rapidfuzz import fuzz

from pils_service import validate
from pils_service.ocr import OcrResult, Word
from pils_service.parsers.base import (
    ParseContext,
    ParseResult,
    group_lines,
    join,
    min_conf,
    register,
)

# Row labels in the order they appear on the receipt.
_LABELS = (
    ("status", "status"),
    ("message", "message"),
    ("reference", "reference"),
    ("date", "transaction date"),
    ("from", "from"),
    ("to", "to"),
    ("amount", "amount"),
    ("remarks", "remarks"),
)
_ORDER = [key for key, _ in _LABELS]
_LABEL_MATCH = 75  # minimum fuzz.ratio for a label to count as read

_REFERENCE_RE = re.compile(r"^[A-Z]{4}\d{12}$")
_HEADER_AMOUNT_RE = re.compile(r"^[\d,OoIlSB]+\.[\dOoIlSB]{2}$")
_ROW_AMOUNT_RE = re.compile(r"^([A-Z]{3})?\s*(.+)$")
_CURRENCIES = frozenset({"MVR", "USD"})
# 13 digits: BML. 17 digits: MIB (transfers to other banks).
_ACCOUNT_LENGTHS = frozenset({13, 17})
_STATUS = {"SUCCESS": "successful", "SUCCESSFUL": "successful", "FAILED": "failed", "PENDING": "pending"}

_LABEL_MARGIN = 0.10  # labels start within this fraction of the width
_LABEL_GAP = 0.03  # larger gaps than this end the label


@dataclass(slots=True)
class _Row:
    y: float
    label: list[Word]
    key: str | None = None
    values: list[list[Word]] | None = None  # value lines, top to bottom

    @property
    def value_words(self) -> list[Word]:
        return [w for line in self.values or [] for w in line]


def _find_rows(ocr: OcrResult, separators: list[int]) -> list[_Row]:
    width = ocr.width
    rows: list[_Row] = []
    label_ids: set[int] = set()
    for line in group_lines(ocr.words):
        if line[0].left > _LABEL_MARGIN * width:
            continue
        label = [line[0]]
        for word in line[1:]:
            if word.left - label[-1].right > _LABEL_GAP * width:
                break
            label.append(word)
        label_ids.update(id(w) for w in label)
        rows.append(_Row(y=sum(w.y_center for w in label) / len(label), label=label))
    if not rows:
        return rows

    # Row boundaries: the separator lines between two labels when they were
    # found, otherwise the midpoint between them. When a label was missed
    # entirely there are two separators in the gap, and the words between them
    # belong to neither neighbour.
    tops: list[float] = [0.0]
    bottoms: list[float] = []
    for row, below in zip(rows, rows[1:]):
        between = [s for s in separators if row.y < s < below.y]
        middle = (row.y + below.y) / 2
        bottoms.append(between[0] if between else middle)
        tops.append(between[-1] if between else middle)
    if bottoms:
        tops[0] = 2 * rows[0].y - bottoms[0]
        bottoms.append(2 * rows[-1].y - tops[-1])
    else:
        height = rows[0].label[0].bottom - rows[0].label[0].top
        tops[0] = rows[0].y - 2 * height
        bottoms.append(rows[0].y + 2 * height)

    for row, top, bottom in zip(rows, tops, bottoms):
        label_right = row.label[-1].right
        row.values = group_lines(
            [
                w
                for w in ocr.words
                if id(w) not in label_ids and top < w.y_center < bottom and w.left > label_right
            ]
        )
    return rows


def _name_rows(rows: list[_Row]) -> dict[str, _Row]:
    """Identify each row by its label, falling back to its position between known rows."""
    best: dict[str, tuple[float, _Row]] = {}
    for row in rows:
        text = join(row.label).lower()
        scored = max(((fuzz.ratio(text, label), key) for key, label in _LABELS))
        score, key = scored
        if score >= _LABEL_MATCH and score > best.get(key, (0, None))[0]:
            best[key] = (score, row)
    for key, (_, row) in best.items():
        row.key = key

    # A row with an unreadable label is named only when it is the single row
    # between two named neighbours that have exactly one label missing between them.
    for index, row in enumerate(rows):
        if row.key is not None:
            continue
        before = rows[index - 1].key if index > 0 else "<start>"
        after = rows[index + 1].key if index + 1 < len(rows) else "<end>"
        if before is None or after is None:
            continue
        low = _ORDER.index(before) if before in _ORDER else -1
        high = _ORDER.index(after) if after in _ORDER else len(_ORDER)
        if high - low == 2:
            row.key = _ORDER[low + 1]
    return {row.key: row for row in rows if row.key}


@register
class BmlParser:
    name = "bml"

    def detect(self, ocr: OcrResult) -> float:
        text = ocr.text.lower()
        score = 0.0
        if fuzz.partial_ratio("bank of maldives", text) >= 85:
            score += 0.6
        if fuzz.partial_ratio("transfer transaction", text) >= 85:
            score += 0.2
        if re.search(r"\bBL[A-Z]{2}\d{12}\b", ocr.text):
            score += 0.4
        if sum(fuzz.partial_ratio(label, text) >= 90 for _, label in _LABELS) >= 6:
            score += 0.2
        return min(score, 1.0)

    def parse(self, ctx: ParseContext) -> ParseResult:
        result = ParseResult()
        all_rows = _find_rows(ctx.ocr, ctx.separators)
        rows = _name_rows(all_rows)

        self._status(result, rows.get("status"))
        self._reference(result, rows.get("reference"), ctx)
        self._date(result, rows.get("date"), ctx)
        self._sender(result, rows.get("from"))
        self._recipient(result, rows.get("to"))
        self._amount(result, rows.get("amount"), all_rows, ctx)
        self._remarks(result, rows.get("remarks"))
        return result

    # --- fields -----------------------------------------------------------

    def _status(self, result: ParseResult, row: _Row | None) -> None:
        if row is None or not row.value_words:
            return
        raw = join(row.value_words).upper()
        status = _STATUS.get(raw)
        if status is None:
            result.reject("status", "unrecognised status")
            return
        result.set("status", status, min_conf(row.value_words))
        if status != "successful":
            result.warnings.append(f"status: transfer is {status}")
            result.needs_review = True

    def _reference(self, result: ParseResult, row: _Row | None, ctx: ParseContext) -> None:
        if row is None or not row.value_words:
            return
        words = row.value_words
        candidate, conf = self._clean_reference(join(words)), min_conf(words)
        if candidate is None:
            text, conf = ctx.reread(words, "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
            candidate = self._clean_reference(text)
        if candidate is None:
            result.reject("reference_number", "does not match the BML reference pattern")
            return
        result.set("reference_number", candidate, conf)

    @staticmethod
    def _clean_reference(text: str) -> str | None:
        compact = re.sub(r"\s+", "", text).upper()
        candidate = compact[:4] + validate.fix_digits(compact[4:])
        return candidate if _REFERENCE_RE.match(candidate) else None

    def _date(self, result: ParseResult, row: _Row | None, ctx: ParseContext) -> None:
        if row is None or not row.value_words:
            return
        words = row.value_words
        conf = min_conf(words)
        day, time, error = validate.parse_datetime(join(words), ctx.now, ctx.max_age_days)
        if error == "not a recognised date":
            text, conf = ctx.reread(words, "0123456789/:. ")
            day, time, error = validate.parse_datetime(text, ctx.now, ctx.max_age_days)
        if day is None:
            result.reject("transaction_date", error or "not a recognised date")
            return
        result.set("transaction_date", day, conf)
        result.set("transaction_time", time, conf)

    def _sender(self, result: ParseResult, row: _Row | None) -> None:
        if row is not None and row.value_words:
            result.set("sender_name", join(row.value_words), min_conf(row.value_words))

    def _recipient(self, result: ParseResult, row: _Row | None) -> None:
        if row is None or not row.values:
            return
        lines = list(row.values)
        # The account number is the last line when that line is mostly digits.
        last = validate.fix_digits(join(lines[-1]))
        if sum(c.isdigit() for c in last) >= max(6, len(last) - 2):
            account_words = lines.pop()
            account = validate.normalize_account(join(account_words), _ACCOUNT_LENGTHS)
            if account is None:
                result.reject("recipient_account", "not a valid account number")
            else:
                result.set("recipient_account", account, min_conf(account_words))
        name_words = [w for line in lines for w in line]
        if name_words:
            result.set("recipient_name", join(name_words), min_conf(name_words))

    def _amount(
        self, result: ParseResult, row: _Row | None, all_rows: list[_Row], ctx: ParseContext
    ) -> None:
        row_amount = row_currency = header_amount = header_currency = None
        confs: list[float] = []

        if row is not None and row.value_words:
            words = row.value_words
            row_amount, row_currency = self._split_amount(join(words))
            conf = min_conf(words)
            if row_amount is None:
                text, conf = ctx.reread(words, "MVRUSD0123456789., ")
                row_amount, row_currency = self._split_amount(text)
            if row_amount is not None:
                confs.append(conf)

        # Header: the tallest amount-like word above the first row.
        first_top = min((w.top for r in all_rows for w in r.label), default=ctx.ocr.height)
        header = [w for w in ctx.ocr.words if w.bottom < first_top]
        amounts = [w for w in header if _HEADER_AMOUNT_RE.match(w.text)]
        if amounts:
            word = max(amounts, key=lambda w: w.bottom - w.top)
            header_amount = validate.normalize_amount(word.text)
            if header_amount is not None:
                confs.append(word.conf)
        header_currency = next((w.text for w in header if w.text in _CURRENCIES), None)

        if row_amount and header_amount and row_amount != header_amount:
            result.reject("amount", "header amount and Amount row disagree")
        elif row_amount or header_amount:
            result.set("amount", row_amount or header_amount, min(confs))
            if not (row_amount and header_amount):
                result.warnings.append("amount: could not be cross-checked against the header")
                result.needs_review = True
        elif row is not None or amounts:
            result.reject("amount", "not a valid amount")

        if row_currency and header_currency and row_currency != header_currency:
            result.reject("currency", "header currency and Amount row disagree")
        elif row_currency or header_currency:
            result.set("currency", row_currency or header_currency)

    @staticmethod
    def _split_amount(text: str) -> tuple[str | None, str | None]:
        match = _ROW_AMOUNT_RE.match(text.strip())
        if not match:
            return None, None
        currency = match.group(1) if match.group(1) in _CURRENCIES else None
        return validate.normalize_amount(match.group(2)), currency

    def _remarks(self, result: ParseResult, row: _Row | None) -> None:
        if row is not None and row.value_words:
            result.set("remarks", join(row.value_words), min_conf(row.value_words))
