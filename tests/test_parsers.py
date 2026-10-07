from __future__ import annotations

from datetime import datetime, timezone

import cv2
import numpy as np
import pytest

from pils_service import pipeline, validate
from pils_service.ocr import OcrResult, Word
from pils_service.parsers.base import REQUIRED_FIELDS, ParseContext, all_parsers
from tests.conftest import NOW, fixture_cases

CASES = fixture_cases()
needs_fixtures = pytest.mark.skipif(not CASES, reason="no receipts in tests/fixtures (kept out of git)")


# --- fixture tests: the main accuracy check --------------------------------


@needs_fixtures
@pytest.mark.parametrize("image,expected", CASES, ids=[c[0].name for c in CASES])
def test_fixture(image, expected, pool, settings):
    outcome = pipeline.run(image.read_bytes(), pool, settings, now=NOW)
    assert outcome.format == expected["format"]
    assert outcome.data == expected["data"]
    assert outcome.needs_review is expected.get("needs_review", False)


def _variants(data: bytes) -> dict[str, bytes]:
    image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    height, width = image.shape[:2]

    def encode(img, ext=".jpg", params=()):
        return cv2.imencode(ext, img, list(params))[1].tobytes()

    return {
        "smaller": encode(cv2.resize(image, (int(width * 0.75), int(height * 0.75)), interpolation=cv2.INTER_AREA)),
        "larger": encode(cv2.resize(image, (width * 2, height * 2), interpolation=cv2.INTER_CUBIC)),
        "recompressed": encode(image, ".jpg", (cv2.IMWRITE_JPEG_QUALITY, 35)),
        "png": encode(image, ".png"),
        "webp": encode(image, ".webp"),
        "dark": encode(cv2.bitwise_not(image), ".png"),
    }


@needs_fixtures
@pytest.mark.parametrize("variant", ["smaller", "larger", "recompressed", "png", "webp", "dark"])
@pytest.mark.parametrize("image,expected", CASES, ids=[c[0].name for c in CASES])
def test_degraded_variant_is_never_wrong(image, expected, variant, pool, settings):
    """A rescaled or recompressed receipt gives the right value or null, never a wrong one."""
    outcome = pipeline.run(_variants(image.read_bytes())[variant], pool, settings, now=NOW)
    assert outcome.format == expected["format"]
    for name in REQUIRED_FIELDS:
        value = outcome.data[name]
        if value is None:
            assert outcome.needs_review
        else:
            assert value == expected["data"][name]


# --- parser unit tests on OCR output with realistic misreads ---------------

# Word boxes of a real BML receipt at 1000 px width.
_BML_WORDS = [
    ((158, 285, 251, 309), "Thank"), ((261, 292, 322, 315), "you."), ((332, 285, 457, 309), "Transfer"),
    ((466, 285, 634, 309), "transaction"), ((646, 285, 667, 309), "is"), ((679, 285, 840, 309), "successful."),
    ((377, 415, 621, 472), "140.00"), ((452, 512, 548, 545), "MVR"),
    ((63, 669, 154, 693), "Status"), ((756, 667, 935, 696), "SUCCESS"),
    ((63, 820, 198, 851), "Message"), ((281, 788, 400, 819), "Thank"), ((413, 798, 491, 828), "you."),
    ((505, 788, 665, 819), "Transfer"), ((676, 789, 895, 819), "transaction"), ((912, 789, 936, 819), "is"),
    ((732, 845, 935, 877), "successful."),
    ((64, 970, 214, 995), "Reference"), ((553, 969, 935, 999), "BLAZ833864555033"),
    ((62, 1093, 237, 1117), "Transaction"), ((249, 1092, 317, 1117), "date"),
    ((588, 1091, 814, 1121), "27/09/2026"), ((831, 1093, 935, 1121), "09:49"),
    ((64, 1215, 137, 1239), "From"), ((572, 1213, 936, 1243), "MOHD.W.IBRAHIM"),
    ((62, 1366, 94, 1390), "To"), ((637, 1335, 775, 1365), "RIYASA"), ((786, 1335, 936, 1365), "AHMED"),
    ((637, 1394, 937, 1423), "7730000351257"),
    ((62, 1517, 179, 1541), "Amount"), ((711, 1516, 794, 1544), "MVR"), ((812, 1517, 935, 1544), "140.00"),
    ((64, 1638, 193, 1663), "Remarks"), ((741, 1636, 935, 1667), "Rihaakuru"),
    ((362, 1911, 440, 1937), "Bank"), ((452, 1911, 484, 1937), "of"), ((494, 1911, 639, 1937), "Maldives"),
]
_SEPARATORS = [741, 921, 1043, 1165, 1287, 1467, 1589]


def _parse(replace: dict[str, str | None] | None = None, separators=_SEPARATORS, now: datetime = NOW):
    """Parse the reference receipt with some words replaced (None removes the word)."""
    replace = dict(replace or {})
    words = []
    for box, text in _BML_WORDS:
        if text in replace:
            text = replace.pop(text)  # only the first occurrence
            if text is None:
                continue
        words.append(Word(text, *box, conf=0.95, line=0))
    ocr = OcrResult(words=words, lines=[" ".join(w.text for w in words)], width=1000, height=2008)
    ctx = ParseContext(
        ocr=ocr,
        image=np.zeros((2008, 1000), np.uint8),
        separators=list(separators),
        now=now,
        max_age_days=365,
        # The second pass reads the same thing again.
        reread=lambda ws, whitelist: (" ".join(w.text for w in ws), 0.5),
    )
    return all_parsers()["bml"].parse(ctx)


def test_bml_clean_text():
    result = _parse()
    assert result.fields == {
        "amount": "140.00",
        "currency": "MVR",
        "transaction_date": "2026-09-27",
        "transaction_time": "09:49:00",
        "reference_number": "BLAZ833864555033",
        "sender_name": "MOHD.W.IBRAHIM",
        "recipient_name": "RIYASA AHMED",
        "recipient_account": "7730000351257",
        "recipient_bank": None,
        "status": "successful",
        "remarks": "Rihaakuru",
    }
    assert not result.needs_review and not result.warnings


def test_bml_without_separator_lines():
    assert _parse(separators=[]).fields == _parse().fields


@pytest.mark.parametrize("misread", ["a", "lo", "T0", "|"])
def test_bml_unreadable_to_label_is_placed_by_position(misread):
    result = _parse({"To": misread})
    assert result.fields["recipient_name"] == "RIYASA AHMED"
    assert result.fields["recipient_account"] == "7730000351257"


def test_bml_misread_message_label_does_not_shift_rows():
    result = _parse({"Message": "masiege"})
    assert result.fields["reference_number"] == "BLAZ833864555033"
    assert result.fields["status"] == "successful"


def test_bml_reference_letter_for_digit_is_corrected():
    assert _parse({"BLAZ833864555033": "BLAZ8338645550S3"}).fields["reference_number"] == "BLAZ833864555053"
    assert _parse({"BLAZ833864555033": "BLAZ83386455503O"}).fields["reference_number"] == "BLAZ833864555030"


@pytest.mark.parametrize("misread", ["BLAZ83386455503", "BLAZ8338645550333", "BLA2833864555033", "BLAZ83386455X033"])
def test_bml_bad_reference_is_null(misread):
    result = _parse({"BLAZ833864555033": misread})
    assert result.fields["reference_number"] is None
    assert result.needs_review
    assert any(w.startswith("reference_number:") for w in result.warnings)


def test_bml_amount_disagreeing_with_header_is_null():
    result = _parse({"140.00": "740.00"})  # header misread; Amount row still says 140.00
    assert result.fields["amount"] is None
    assert result.needs_review
    assert any("disagree" in w for w in result.warnings)


def test_bml_amount_without_decimal_point_is_not_guessed():
    result = _parse({"140.00": "14000"})  # header lost its decimal point
    assert result.fields["amount"] == "140.00"  # from the Amount row only
    assert result.needs_review  # the header could not confirm it


def test_bml_missed_amount_label_does_not_leak_into_other_rows():
    result = _parse({"Amount": None})
    assert result.fields["remarks"] == "Rihaakuru"
    assert result.fields["recipient_account"] == "7730000351257"
    assert result.fields["amount"] == "140.00"  # header only
    assert result.needs_review


def test_bml_thousands_separator():
    words = [(b, "1,250.50" if t == "140.00" else t) for b, t in _BML_WORDS]
    ocr_words = [Word(t, *b, conf=0.95, line=0) for b, t in words]
    ocr = OcrResult(words=ocr_words, lines=[], width=1000, height=2008)
    ctx = ParseContext(ocr, np.zeros((2008, 1000), np.uint8), list(_SEPARATORS), NOW, 365, lambda ws, wl: ("", 0.0))
    assert all_parsers()["bml"].parse(ctx).fields["amount"] == "1250.50"


def test_bml_impossible_date_is_null():
    result = _parse({"27/09/2026": "37/09/2026"})
    assert result.fields["transaction_date"] is None
    assert result.fields["transaction_time"] is None
    assert result.needs_review


def test_bml_future_date_is_null():
    result = _parse(now=datetime(2026, 9, 1, tzinfo=timezone.utc))
    assert result.fields["transaction_date"] is None
    assert any("future" in w for w in result.warnings)


def test_bml_old_date_is_null():
    result = _parse(now=datetime(2028, 1, 1, tzinfo=timezone.utc))
    assert result.fields["transaction_date"] is None


def test_bml_time_with_dot_separator():
    assert _parse({"09:49": "09.49"}).fields["transaction_time"] == "09:49:00"


def test_bml_bad_account_is_null_and_name_kept():
    result = _parse({"7730000351257": "77300003512"})
    assert result.fields["recipient_account"] is None
    assert result.fields["recipient_name"] == "RIYASA AHMED"
    assert result.needs_review


def test_bml_names_are_not_digit_corrected():
    assert _parse({"MOHD.W.IBRAHIM": "BOB.SOLIS"}).fields["sender_name"] == "BOB.SOLIS"


def test_bml_failed_status_needs_review():
    result = _parse({"SUCCESS": "FAILED"})
    assert result.fields["status"] == "failed"
    assert result.needs_review


def test_bml_missing_remarks():
    result = _parse({"Rihaakuru": None})
    assert result.fields["remarks"] is None
    assert not result.needs_review


def test_bml_detection():
    parser = all_parsers()["bml"]
    text = " ".join(t for _, t in _BML_WORDS)
    assert parser.detect(OcrResult(lines=[text])) >= 0.5
    assert parser.detect(OcrResult(lines=[text.replace("Maldives", "Maldlves")])) >= 0.5
    assert parser.detect(OcrResult(lines=["Maldives Islamic Bank transfer receipt 100.00"])) < 0.5
    assert parser.detect(OcrResult(lines=["Grocery store total 45.00 thank you"])) < 0.5


# --- validation helpers ----------------------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("140.00", "140.00"),
        ("1,250.50", "1250.50"),
        ("12,345,678.90", "12345678.90"),
        ("1O0.5O", "100.50"),
        ("0.00", None),
        ("140", None),
        ("140.0", None),
        ("1,25.00", None),
        ("14o.oo.oo", None),
        ("abc", None),
    ],
)
def test_normalize_amount(text, expected):
    assert validate.normalize_amount(text) == expected


def test_parse_datetime_without_time():
    assert validate.parse_datetime("27/09/2026", NOW, 365) == ("2026-09-27", None, None)
