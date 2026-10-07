"""Settings, read from PILS_SERVICE_* environment variables."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from typing import Annotated

ENV_FILE = Path(os.environ.get("PILS_SERVICE_ENV_FILE", "/etc/pils-service/pils-service.env"))
# The file is readable only by the service user and root. Other users running
# the CLI fall back to the defaults.
_READABLE_ENV_FILE = ENV_FILE if os.access(ENV_FILE, os.R_OK) else None

# Checked in order when PILS_SERVICE_TESSDATA_PATH is not set.
_TESSDATA_CANDIDATES = (
    "/usr/local/share/pils-service/tessdata",
    "/usr/share/tesseract-ocr/5/tessdata",
    "/usr/share/tessdata",
    "/opt/homebrew/share/tessdata",
    "/usr/local/share/tessdata",
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PILS_SERVICE_", env_file=_READABLE_ENV_FILE, extra="ignore")

    # Optional extra key (listed as `env`). Keys normally live in the database.
    api_key: str | None = None
    host: str = "127.0.0.1"
    port: int = 8000
    workers: int = os.cpu_count() or 1
    engines_per_worker: int = 2
    db_path: Path = Path("/var/lib/pils-service/scans.db")
    tessdata_path: str | None = None
    ocr_langs: str = "eng"
    ocr_psm: int = 11
    target_width: int = 1000
    max_image_mb: int = 10
    url_allowlist: Annotated[list[str], NoDecode] = []
    confidence_threshold: float = 0.80
    max_receipt_age_days: int = 365
    rate_limit_per_min: int = 60
    log_result_fields: bool = True
    log_retention_days: int = 30
    save_failed_images: bool = False

    @field_validator("url_allowlist", mode="before")
    @classmethod
    def _split_hosts(cls, value: object) -> object:
        if isinstance(value, str):
            return [h.strip().lower() for h in value.split(",") if h.strip()]
        return value

    @property
    def max_image_bytes(self) -> int:
        return self.max_image_mb * 1024 * 1024

    def resolve_tessdata(self) -> str:
        if self.tessdata_path:
            return self.tessdata_path
        lang = self.ocr_langs.split("+")[0]
        for candidate in _TESSDATA_CANDIDATES:
            if Path(candidate, f"{lang}.traineddata").is_file():
                return candidate
        raise RuntimeError(
            f"No tessdata directory with {lang}.traineddata found. Set PILS_SERVICE_TESSDATA_PATH."
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
