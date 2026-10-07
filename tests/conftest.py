from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from pils_service.config import Settings, get_settings
from pils_service.ocr import TesseractPool

FIXTURES = Path(__file__).parent / "fixtures"
API_KEY = "test-key"
# Fixed clock so date validation does not depend on when the tests run.
NOW = datetime(2026, 10, 2, 12, 0, tzinfo=timezone.utc)


def fixture_cases() -> list[tuple[Path, dict]]:
    """Every (image, expected) pair under tests/fixtures/<format>/."""
    cases = []
    for expected in sorted(FIXTURES.glob("*/*.json")):
        images = [p for p in expected.parent.glob(f"{expected.stem}.*") if p.suffix != ".json"]
        if images:
            cases.append((images[0], json.loads(expected.read_text())))
    return cases


@pytest.fixture(scope="session")
def settings(tmp_path_factory) -> Settings:
    return Settings(
        _env_file=None,
        api_key=API_KEY,
        db_path=tmp_path_factory.mktemp("db") / "scans.db",
        max_receipt_age_days=365,
    )


@pytest.fixture(scope="session")
def pool(settings: Settings) -> TesseractPool:
    return TesseractPool(settings.resolve_tessdata(), settings.ocr_langs, settings.ocr_psm, size=1)


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Environment for code that reads settings itself (the API and the CLI)."""
    monkeypatch.setenv("PILS_SERVICE_ENV_FILE", str(tmp_path / "missing.env"))
    monkeypatch.setenv("PILS_SERVICE_API_KEY", API_KEY)
    monkeypatch.setenv("PILS_SERVICE_DB_PATH", str(tmp_path / "scans.db"))
    monkeypatch.setenv("PILS_SERVICE_MAX_IMAGE_MB", "1")
    monkeypatch.setenv("PILS_SERVICE_MAX_RECEIPT_AGE_DAYS", "100000")
    monkeypatch.setenv("PILS_SERVICE_URL_ALLOWLIST", "storage.example.com")
    monkeypatch.setenv("PILS_SERVICE_RATE_LIMIT_PER_MIN", "0")
    monkeypatch.setenv("PILS_SERVICE_WORKERS", "1")
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()
