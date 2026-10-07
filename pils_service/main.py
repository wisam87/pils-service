"""FastAPI app: startup, /scan and /health."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import orjson
from fastapi import FastAPI, Request
from pydantic import ValidationError
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.responses import Response

from pils_service import __version__, fetch, pipeline, preprocess
from pils_service.auth import presented_key
from pils_service.config import Settings, get_settings
from pils_service.models import ScanUrlRequest, error_body, new_scan_id, success_body
from pils_service.ocr import TesseractPool
from pils_service.pipeline import ScanError, ScanOutcome
from pils_service.ratelimit import RateLimiter
from pils_service.store import ScanRecord, Store, prune_images

logger = logging.getLogger("pils-service")
_PRUNE_INTERVAL_SECONDS = 24 * 3600


def failed_images_dir(settings: Settings) -> Path:
    return settings.db_path.parent / "failed"


def _json(body: dict[str, Any], status: int = 200, background: BackgroundTask | None = None) -> Response:
    return Response(
        orjson.dumps(body), status_code=status, media_type="application/json", background=background
    )


async def _prune_daily(app: FastAPI) -> None:
    settings: Settings = app.state.settings
    while True:
        try:
            await run_in_threadpool(app.state.store.prune, settings.log_retention_days)
            await run_in_threadpool(
                prune_images, failed_images_dir(settings), settings.log_retention_days
            )
        except Exception:
            logger.exception("prune failed")
        await asyncio.sleep(_PRUNE_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False

    app.state.settings = settings
    app.state.started = time.monotonic()
    app.state.limiter = RateLimiter(settings.rate_limit_per_min)
    app.state.store = Store(settings.db_path)
    app.state.store.sync_env_key(settings.api_key)
    if not app.state.store.has_active_keys():
        app.state.store.close()
        raise RuntimeError("No API key exists. Create one with `pils-service key create <name>`.")
    app.state.http = fetch.new_client()
    # Engines are loaded here, once per worker, never inside a request.
    app.state.pool = TesseractPool(
        settings.resolve_tessdata(), settings.ocr_langs, settings.ocr_psm, settings.engines_per_worker
    )
    pruner = asyncio.create_task(_prune_daily(app))
    try:
        yield
    finally:
        pruner.cancel()
        await app.state.http.aclose()
        app.state.pool.close()
        app.state.store.close()


app = FastAPI(title="Pils Service", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/health")
async def health(request: Request) -> Response:
    state = request.app.state
    engine_loaded = getattr(state, "pool", None) is not None
    db_writable = await run_in_threadpool(state.store.is_writable)
    ok = engine_loaded and db_writable
    return _json(
        {
            "status": "ok" if ok else "degraded",
            "version": __version__,
            "uptime_seconds": int(time.monotonic() - state.started),
            "engine_loaded": engine_loaded,
            "db_writable": db_writable,
        },
        200 if ok else 503,
    )


async def _read_input(request: Request, settings: Settings) -> tuple[str, bytes | None, str | None, str | None, bool]:
    """Returns (source, image bytes, image url, format_hint, include_raw_text)."""
    declared = request.headers.get("content-length")
    # A little headroom for multipart framing around the image.
    if declared and declared.isdigit() and int(declared) > settings.max_image_bytes + 64 * 1024:
        raise ScanError("image_too_large", f"Image is larger than {settings.max_image_mb} MB.", 413)

    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type == "multipart/form-data":
        try:
            form = await request.form()
        except Exception:
            raise ScanError("invalid_request", "Malformed multipart body.", 400) from None
        upload = form.get("file")
        if form.get("image_url") is not None and upload is not None:
            raise ScanError("invalid_request", "Send either a file or an image_url, not both.", 400)
        if not isinstance(upload, UploadFile):
            raise ScanError("invalid_request", "Multipart field `file` is required.", 400)
        data = await upload.read(settings.max_image_bytes + 1)
        hint = form.get("format_hint") or request.query_params.get("format_hint")
        raw = form.get("include_raw_text") or request.query_params.get("include_raw_text")
        return "upload", data, None, str(hint) if hint else None, _truthy(raw)

    if content_type == "application/json":
        try:
            payload = ScanUrlRequest.model_validate_json(await request.body())
        except ValidationError:
            raise ScanError(
                "invalid_request", "JSON body must be {\"image_url\": \"https://...\"}.", 400
            ) from None
        return "url", None, payload.image_url, payload.format_hint, payload.include_raw_text

    raise ScanError(
        "invalid_request",
        "Send multipart/form-data with a `file` field, or JSON with `image_url`.",
        400,
    )


def _truthy(value: object) -> bool:
    return str(value).lower() in ("1", "true", "yes", "on")


@app.post("/scan")
async def scan(request: Request) -> Response:
    state = request.app.state
    settings: Settings = state.settings
    scan_id = new_scan_id()
    started = time.perf_counter()

    # Unauthenticated and throttled requests are not written to the scan log,
    # so that outsiders cannot fill the database.
    client_ip = request.client.host if request.client else "unknown"
    if not state.limiter.allow(client_ip):
        return _json(error_body(scan_id, "rate_limited", "Too many requests."), 429)
    presented = presented_key(request)
    api_key = state.store.find_key(presented) if presented else None
    if api_key is None:
        return _json(error_body(scan_id, "unauthorized", "Missing or wrong API key."), 401)

    timing: dict[str, int] = {"fetch": 0}
    source = "upload"
    data: bytes | None = None
    outcome: ScanOutcome | None = None
    error: ScanError | None = None
    include_raw_text = False
    try:
        source, data, url, format_hint, include_raw_text = await _read_input(request, settings)
        if url is not None:
            fetch_started = time.perf_counter()
            try:
                data = await fetch.fetch_image(
                    state.http, url, settings.url_allowlist, settings.max_image_bytes
                )
            except fetch.UrlNotAllowed as exc:
                raise ScanError("url_not_allowed", str(exc), 400) from None
            except fetch.TooLarge:
                raise ScanError(
                    "image_too_large", f"Image is larger than {settings.max_image_mb} MB.", 413
                ) from None
            except fetch.FetchFailed as exc:
                raise ScanError("fetch_failed", str(exc), 502) from None
            finally:
                timing["fetch"] = round((time.perf_counter() - fetch_started) * 1000)
        assert data is not None
        outcome = await run_in_threadpool(
            pipeline.run, data, state.pool, settings, format_hint=format_hint, timing=timing
        )
    except ScanError as exc:
        error = exc
    except Exception:
        logger.exception("scan %s failed", scan_id)
        error = ScanError("internal_error", "Unexpected error.", 500)

    timing["total"] = round((time.perf_counter() - started) * 1000)
    record = ScanRecord(
        id=scan_id,
        source=source,
        success=outcome is not None,
        duration_ms=timing["total"],
        format=outcome.format if outcome else None,
        needs_review=outcome.needs_review if outcome else False,
        error_code=error.code if error else None,
        timing=timing,
        image_bytes=len(data) if data is not None else None,
        result=outcome.data if outcome else None,
        warnings=outcome.warnings if outcome else None,
        key_id=api_key["id"],
    )
    background = BackgroundTask(_log_scan, state, record, data)
    if outcome is not None:
        return _json(success_body(scan_id, outcome, include_raw_text), 200, background)
    assert error is not None
    return _json(error_body(scan_id, error.code, error.message), error.status, background)


def _log_scan(state: Any, record: ScanRecord, data: bytes | None) -> None:
    """Runs after the response has been sent."""
    settings: Settings = state.settings
    try:
        if data is not None:
            record.image_sha256 = hashlib.sha256(data).hexdigest()
        state.store.insert(record, settings.log_result_fields)
        if settings.save_failed_images and not record.success and data:
            kind = preprocess.sniff_type(data)
            if kind is not None:
                directory = failed_images_dir(settings)
                directory.mkdir(parents=True, exist_ok=True)
                (directory / f"{record.id}.{kind}").write_bytes(data)
    except Exception:
        logger.exception("could not write scan log for %s", record.id)
    logger.info(
        json.dumps(
            {
                "scan_id": record.id,
                "format": record.format,
                "success": record.success,
                "needs_review": record.needs_review,
                "duration_ms": record.duration_ms,
                "error_code": record.error_code,
            }
        )
    )
