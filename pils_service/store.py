"""SQLite store: the scan log and the API keys."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ulid import ULID

_SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (
    id            TEXT PRIMARY KEY,
    created_at    TEXT NOT NULL,
    source        TEXT NOT NULL,
    format        TEXT,
    success       INTEGER NOT NULL,
    needs_review  INTEGER NOT NULL,
    error_code    TEXT,
    duration_ms   INTEGER NOT NULL,
    timing_json   TEXT,
    image_bytes   INTEGER,
    image_sha256  TEXT,
    result_json   TEXT,
    warnings_json TEXT,
    key_id        TEXT
);
CREATE INDEX IF NOT EXISTS scans_created_at ON scans (created_at);

CREATE TABLE IF NOT EXISTS api_keys (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL UNIQUE,
    key_hash      TEXT NOT NULL UNIQUE,
    key_prefix    TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    disabled      INTEGER NOT NULL DEFAULT 0,
    request_count INTEGER NOT NULL DEFAULT 0,
    last_used_at  TEXT
);
"""

# Name of the key that comes from PILS_SERVICE_API_KEY in the environment.
ENV_KEY_NAME = "env"
_KEY_PREFIX_LENGTH = 8


class KeyExists(Exception):
    pass


@dataclass(slots=True)
class ScanRecord:
    id: str
    source: str
    success: bool
    duration_ms: int
    format: str | None = None
    needs_review: bool = False
    error_code: str | None = None
    timing: dict[str, int] | None = None
    image_bytes: int | None = None
    image_sha256: str | None = None
    result: dict[str, Any] | None = None
    warnings: list[str] | None = None
    key_id: str | None = None


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def hash_key(key: str) -> str:
    """Keys are long random strings, so a plain SHA-256 is enough to store them safely."""
    return hashlib.sha256(key.encode()).hexdigest()


def mask_result(result: dict[str, Any]) -> dict[str, Any]:
    """Copy of the extracted fields with account numbers masked to the last 4 digits."""
    masked = dict(result)
    for key, value in masked.items():
        if "account" in key and isinstance(value, str) and len(value) > 4:
            masked[key] = "*" * (len(value) - 4) + value[-4:]
    return masked


class Store:
    def __init__(self, path: Path, readonly: bool = False) -> None:
        self.path = Path(path)
        self.readonly = readonly
        self._lock = threading.Lock()
        if readonly:
            self._db = sqlite3.connect(
                f"file:{self.path}?mode=ro", uri=True, check_same_thread=False, timeout=5
            )
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(self.path, check_same_thread=False, timeout=5)
            self._setup()
            self._fix_owner()
        self._db.row_factory = sqlite3.Row

    def _setup(self) -> None:
        # Several workers open the database at the same moment on startup, and
        # switching to WAL does not wait for a lock, so retry briefly.
        for attempt in range(50):
            try:
                self._db.execute("PRAGMA journal_mode=WAL")
                self._db.execute("PRAGMA synchronous=NORMAL")
                self._db.executescript(_SCHEMA)
                columns = {row[1] for row in self._db.execute("PRAGMA table_info(scans)")}
                if "key_id" not in columns:  # database from before API keys were tracked
                    self._db.execute("ALTER TABLE scans ADD COLUMN key_id TEXT")
                self._db.commit()
                return
            except sqlite3.OperationalError:
                if attempt == 49:
                    raise
                time.sleep(0.1)

    def _fix_owner(self) -> None:
        """When root uses the CLI, keep the files owned by the service user."""
        if self.readonly or not hasattr(os, "geteuid") or os.geteuid() != 0:
            return
        owner = self.path.parent.stat()
        for suffix in ("", "-wal", "-shm"):
            target = Path(f"{self.path}{suffix}")
            if target.exists():
                os.chown(target, owner.st_uid, owner.st_gid)
                target.chmod(0o660)

    def close(self) -> None:
        self._fix_owner()
        self._db.close()

    # --- API keys ---------------------------------------------------------

    def create_key(self, name: str, key: str | None = None) -> str:
        """Add a key and return it. The key itself is not stored, only its hash."""
        key = key or f"pils_{secrets.token_urlsafe(32)}"
        try:
            with self._lock:
                self._db.execute(
                    "INSERT INTO api_keys (id, name, key_hash, key_prefix, created_at) VALUES (?,?,?,?,?)",
                    (str(ULID()), name, hash_key(key), key[:_KEY_PREFIX_LENGTH], utc_now()),
                )
                self._db.commit()
        except sqlite3.IntegrityError:
            self._db.rollback()
            raise KeyExists(name) from None
        return key

    def sync_env_key(self, key: str | None) -> None:
        """Keep the `env` key in step with PILS_SERVICE_API_KEY: updated when set, removed when not."""
        with self._lock:
            if key:
                self._db.execute(
                    "INSERT INTO api_keys (id, name, key_hash, key_prefix, created_at) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(name) DO UPDATE SET key_hash = excluded.key_hash, key_prefix = excluded.key_prefix",
                    (str(ULID()), ENV_KEY_NAME, hash_key(key), key[:_KEY_PREFIX_LENGTH], utc_now()),
                )
            else:
                self._db.execute("DELETE FROM api_keys WHERE name = ?", (ENV_KEY_NAME,))
            self._db.commit()

    def find_key(self, key: str) -> dict[str, Any] | None:
        """The enabled key matching this value, if any."""
        row = self._db.execute(
            "SELECT id, name FROM api_keys WHERE key_hash = ? AND disabled = 0", (hash_key(key),)
        ).fetchone()
        return dict(row) if row else None

    def has_active_keys(self) -> bool:
        return self._db.execute("SELECT 1 FROM api_keys WHERE disabled = 0 LIMIT 1").fetchone() is not None

    def list_keys(self, today_since: str) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT k.id, k.name, k.key_prefix, k.created_at, k.disabled, k.request_count, k.last_used_at, "
            "(SELECT COUNT(*) FROM scans s WHERE s.key_id = k.id AND s.created_at >= ?) AS requests_today "
            "FROM api_keys k ORDER BY k.created_at",
            (today_since,),
        ).fetchall()
        return [{**dict(row), "disabled": bool(row["disabled"])} for row in rows]

    def set_key_disabled(self, name: str, disabled: bool) -> bool:
        with self._lock:
            changed = self._db.execute(
                "UPDATE api_keys SET disabled = ? WHERE name = ?", (int(disabled), name)
            ).rowcount
            self._db.commit()
        return changed > 0

    def delete_key(self, name: str) -> bool:
        with self._lock:
            deleted = self._db.execute("DELETE FROM api_keys WHERE name = ?", (name,)).rowcount
            self._db.commit()
        return deleted > 0

    # --- scan log ---------------------------------------------------------

    def insert(self, record: ScanRecord, log_result_fields: bool = True) -> None:
        """Write one scan and count it against the key that made the request."""
        result = record.result if log_result_fields else None
        now = utc_now()
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO scans (id, created_at, source, format, success, needs_review, "
                "error_code, duration_ms, timing_json, image_bytes, image_sha256, result_json, "
                "warnings_json, key_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    record.id,
                    now,
                    record.source,
                    record.format,
                    int(record.success),
                    int(record.needs_review),
                    record.error_code,
                    record.duration_ms,
                    json.dumps(record.timing) if record.timing is not None else None,
                    record.image_bytes,
                    record.image_sha256,
                    json.dumps(mask_result(result)) if result is not None else None,
                    json.dumps(record.warnings) if record.warnings is not None else None,
                    record.key_id,
                ),
            )
            if record.key_id is not None:
                self._db.execute(
                    "UPDATE api_keys SET request_count = request_count + 1, last_used_at = ? WHERE id = ?",
                    (now, record.key_id),
                )
            self._db.commit()

    def is_writable(self) -> bool:
        try:
            with self._lock:
                self._db.execute("BEGIN IMMEDIATE")
                self._db.execute("ROLLBACK")
            return True
        except sqlite3.Error:
            return False

    _SELECT = (
        "SELECT scans.*, api_keys.name AS key_name FROM scans "
        "LEFT JOIN api_keys ON api_keys.id = scans.key_id"
    )

    def get(self, scan_id: str) -> dict[str, Any] | None:
        row = self._db.execute(f"{self._SELECT} WHERE scans.id = ?", (scan_id,)).fetchone()
        return _row(row) if row else None

    def recent(
        self,
        limit: int = 20,
        *,
        failed: bool = False,
        review: bool = False,
        format: str | None = None,
        since: str | None = None,
        after_id: str | None = None,
        key: str | None = None,
    ) -> list[dict[str, Any]]:
        """Newest scans first."""
        where, params = ["1=1"], []
        if failed:
            where.append("scans.success = 0")
        if review:
            where.append("scans.needs_review = 1")
        if format:
            where.append("scans.format = ?")
            params.append(format)
        if since:
            where.append("scans.created_at >= ?")
            params.append(since)
        if after_id:
            where.append("scans.id > ?")
            params.append(after_id)
        if key:
            where.append("api_keys.name = ?")
            params.append(key)
        rows = self._db.execute(
            f"{self._SELECT} WHERE {' AND '.join(where)} ORDER BY scans.id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
        return [_row(r) for r in rows]

    def stats(self, since: str) -> dict[str, Any]:
        rows = self._db.execute(
            "SELECT scans.format, scans.success, scans.needs_review, scans.error_code, scans.duration_ms, "
            "api_keys.name AS key_name FROM scans LEFT JOIN api_keys ON api_keys.id = scans.key_id "
            "WHERE scans.created_at >= ?",
            (since,),
        ).fetchall()
        by_format: dict[str, list[sqlite3.Row]] = {}
        by_key: dict[str, list[sqlite3.Row]] = {}
        errors: dict[str, int] = {}
        for row in rows:
            by_format.setdefault(row["format"] or "(none)", []).append(row)
            by_key.setdefault(row["key_name"] or "(deleted key)", []).append(row)
            if row["error_code"]:
                errors[row["error_code"]] = errors.get(row["error_code"], 0) + 1
        return {
            "since": since,
            **_summary(rows),
            "by_format": {name: _summary(group) for name, group in sorted(by_format.items())},
            "by_key": {name: _summary(group) for name, group in sorted(by_key.items())},
            "errors": dict(sorted(errors.items(), key=lambda item: -item[1])),
        }

    def prune(self, retention_days: int) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).strftime(
            "%Y-%m-%dT%H:%M:%S"
        )
        with self._lock:
            deleted = self._db.execute("DELETE FROM scans WHERE created_at < ?", (cutoff,)).rowcount
            self._db.commit()
        return deleted


def prune_images(directory: Path, retention_days: int) -> int:
    """Delete saved debug images older than the retention period."""
    if not directory.is_dir():
        return 0
    cutoff = time.time() - retention_days * 86400
    deleted = 0
    for path in directory.iterdir():
        if path.is_file() and path.stat().st_mtime < cutoff:
            path.unlink()
            deleted += 1
    return deleted


def percentile(values: list[int], fraction: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(fraction * len(ordered) + 0.5) - 1))]


def _summary(rows: list[sqlite3.Row]) -> dict[str, Any]:
    count = len(rows)
    durations = [r["duration_ms"] for r in rows]
    succeeded = sum(r["success"] for r in rows)
    return {
        "count": count,
        "success_rate": round(succeeded / count, 4) if count else None,
        "review_rate": round(sum(r["needs_review"] for r in rows) / count, 4) if count else None,
        "avg_ms": round(sum(durations) / count) if count else None,
        "p50_ms": percentile(durations, 0.50),
        "p95_ms": percentile(durations, 0.95),
    }


def _row(row: sqlite3.Row) -> dict[str, Any]:
    record = dict(row)
    record["success"] = bool(record["success"])
    record["needs_review"] = bool(record["needs_review"])
    for column in ("timing_json", "result_json", "warnings_json"):
        value = record.pop(column)
        record[column.removesuffix("_json")] = json.loads(value) if value else None
    return record
