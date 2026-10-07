from __future__ import annotations

import cv2
import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from pils_service import fetch
from pils_service.store import Store
from tests.conftest import API_KEY, fixture_cases

CASES = fixture_cases()
needs_fixtures = pytest.mark.skipif(not CASES, reason="no receipts in tests/fixtures (kept out of git)")
AUTH = {"X-API-Key": API_KEY}


@pytest.fixture
def client(env):
    from pils_service.main import app

    with TestClient(app) as test_client:
        yield test_client


def _text_image(lines: list[str]) -> bytes:
    image = np.full((600, 900), 255, np.uint8)
    for index, line in enumerate(lines):
        cv2.putText(image, line, (40, 80 + index * 70), cv2.FONT_HERSHEY_SIMPLEX, 1.4, 0, 3)
    return cv2.imencode(".png", image)[1].tobytes()


def _upload(client, data: bytes, headers=AUTH, **fields):
    return client.post("/scan", files={"file": ("receipt", data)}, data=fields, headers=headers)


def _assert_error(response, status: int, code: str) -> None:
    body = response.json()
    assert response.status_code == status, body
    assert body["success"] is False
    assert body["error"]["code"] == code
    assert body["scan_id"]
    assert "Traceback" not in response.text


# --- health and auth -------------------------------------------------------


def test_health_needs_no_key(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["engine_loaded"] is True
    assert response.json()["db_writable"] is True


def test_missing_key(client):
    _assert_error(_upload(client, b"x", headers={}), 401, "unauthorized")


def test_wrong_key(client):
    _assert_error(_upload(client, b"x", headers={"X-API-Key": "nope"}), 401, "unauthorized")
    _assert_error(_upload(client, b"x", headers={"Authorization": "Bearer nope"}), 401, "unauthorized")


def test_unauthorized_requests_are_not_logged(client, env):
    _upload(client, b"x", headers={})
    assert Store(env / "scans.db").recent(10) == []


# --- successful scans ------------------------------------------------------


@needs_fixtures
@pytest.mark.parametrize("headers", [AUTH, {"Authorization": f"Bearer {API_KEY}"}])
def test_upload_scan(client, headers):
    image, expected = CASES[0]
    response = _upload(client, image.read_bytes(), headers=headers)
    body = response.json()
    assert response.status_code == 200, body
    assert body["success"] is True
    assert body["format"] == expected["format"]
    assert body["data"] == expected["data"]
    assert body["needs_review"] is False
    assert isinstance(body["data"]["amount"], str)
    assert set(body["timing_ms"]) == {"fetch", "preprocess", "ocr", "parse", "total"}
    assert "raw_text" not in body


@needs_fixtures
def test_raw_text_and_format_hint(client):
    image, expected = CASES[0]
    body = _upload(
        client, image.read_bytes(), include_raw_text="true", format_hint=expected["format"]
    ).json()
    assert body["success"] is True
    assert expected["data"]["reference_number"] in body["raw_text"]


@needs_fixtures
def test_scan_is_logged_with_masked_account(client, env):
    image, expected = CASES[0]
    scan_id = _upload(client, image.read_bytes()).json()["scan_id"]
    row = Store(env / "scans.db").get(scan_id)
    assert row["success"] and row["source"] == "upload" and row["format"] == expected["format"]
    account = expected["data"]["recipient_account"]
    assert row["result"]["recipient_account"] == "*" * (len(account) - 4) + account[-4:]
    assert len(row["image_sha256"]) == 64


@needs_fixtures
def test_url_scan(client, monkeypatch):
    image, expected = CASES[0]

    async def resolve(host):
        return ["93.184.216.34"]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["host"] == "storage.example.com"
        return httpx.Response(200, content=image.read_bytes())

    monkeypatch.setattr(fetch, "resolve", resolve)
    client.app.state.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    response = client.post(
        "/scan", json={"image_url": "https://storage.example.com/receipts/abc.jpg"}, headers=AUTH
    )
    body = response.json()
    assert response.status_code == 200, body
    assert body["data"] == expected["data"]


# --- error codes -----------------------------------------------------------


def test_no_image(client):
    _assert_error(client.post("/scan", headers=AUTH), 400, "invalid_request")
    _assert_error(client.post("/scan", data={"format_hint": "bml"}, headers=AUTH), 400, "invalid_request")


def test_bad_json(client):
    headers = {**AUTH, "Content-Type": "application/json"}
    _assert_error(client.post("/scan", content=b"{not json", headers=headers), 400, "invalid_request")
    _assert_error(client.post("/scan", json={"url": "https://x"}, headers=AUTH), 400, "invalid_request")


def test_both_forms(client):
    response = client.post(
        "/scan",
        files={"file": ("receipt", b"x")},
        data={"image_url": "https://storage.example.com/a.jpg"},
        headers=AUTH,
    )
    _assert_error(response, 400, "invalid_request")


def test_unknown_format_hint(client):
    _assert_error(_upload(client, _text_image(["hello"]), format_hint="bank_x"), 400, "invalid_request")


def test_unsupported_type(client):
    _assert_error(_upload(client, b"%PDF-1.7 not an image"), 415, "unsupported_image_type")
    _assert_error(_upload(client, b"GIF89a" + b"\0" * 50), 415, "unsupported_image_type")


def test_too_large(client):
    _assert_error(_upload(client, b"\xff\xd8\xff" + b"\0" * (1024 * 1024 + 10)), 413, "image_too_large")


def test_corrupt_image(client):
    _assert_error(_upload(client, b"\xff\xd8\xff" + b"garbage" * 20), 422, "unreadable_image")


def test_blank_image(client):
    blank = cv2.imencode(".png", np.full((400, 400), 255, np.uint8))[1].tobytes()
    _assert_error(_upload(client, blank), 422, "unreadable_image")


def test_unknown_format(client):
    image = _text_image(["Corner Shop", "Coffee 4.50", "Sandwich 6.20", "Total 10.70", "Thank you for visiting"])
    _assert_error(_upload(client, image), 422, "unknown_format")


def test_url_errors(client):
    def post(url):
        return client.post("/scan", json={"image_url": url}, headers=AUTH)

    _assert_error(post("http://storage.example.com/a.jpg"), 400, "url_not_allowed")
    _assert_error(post("https://evil.example.org/a.jpg"), 400, "url_not_allowed")


def test_fetch_failure(client, monkeypatch):
    async def resolve(host):
        return ["93.184.216.34"]

    monkeypatch.setattr(fetch, "resolve", resolve)
    client.app.state.http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(404))
    )
    response = client.post("/scan", json={"image_url": "https://storage.example.com/a.jpg"}, headers=AUTH)
    _assert_error(response, 502, "fetch_failed")


def test_failures_are_logged(client, env):
    scan_id = _upload(client, b"%PDF-1.7").json()["scan_id"]
    row = Store(env / "scans.db").get(scan_id)
    assert row["success"] is False and row["error_code"] == "unsupported_image_type"


def test_internal_error_hides_details(client, monkeypatch):
    from pils_service import pipeline

    def explode(*args, **kwargs):
        raise RuntimeError("secret path /var/lib/pils-service")

    monkeypatch.setattr(pipeline, "run", explode)
    response = _upload(client, b"x")
    _assert_error(response, 500, "internal_error")
    assert "secret" not in response.text


def test_rate_limit(env, monkeypatch):
    from pils_service.config import get_settings
    from pils_service.main import app

    monkeypatch.setenv("PILS_SERVICE_RATE_LIMIT_PER_MIN", "3")
    get_settings.cache_clear()
    with TestClient(app) as limited:
        codes = [_upload(limited, b"x", headers={}).status_code for _ in range(5)]
    assert codes == [401, 401, 401, 429, 429]


def test_refuses_to_start_without_any_key(env, monkeypatch):
    from pils_service.config import get_settings
    from pils_service.main import app

    monkeypatch.delenv("PILS_SERVICE_API_KEY")
    get_settings.cache_clear()
    with pytest.raises(RuntimeError, match="No API key"):
        with TestClient(app):
            pass


# --- several keys, counted separately --------------------------------------


def _keys(env) -> dict[str, dict]:
    store = Store(env / "scans.db")
    try:
        return {k["name"]: k for k in store.list_keys("2000-01-01")}
    finally:
        store.close()


def test_keys_work_without_restart_and_are_counted_separately(client, env):
    store = client.app.state.store
    web = store.create_key("web")
    mobile = store.create_key("mobile")
    assert web.startswith("pils_") and web != mobile

    for _ in range(3):
        assert _upload(client, b"%PDF", headers={"Authorization": f"Bearer {web}"}).status_code == 415
    assert _upload(client, b"%PDF", headers={"X-API-Key": mobile}).status_code == 415
    _upload(client, b"%PDF", headers={"X-API-Key": "pils_wrong"})  # 401: counted for nobody

    keys = _keys(env)
    assert keys["web"]["request_count"] == 3 and keys["web"]["requests_today"] == 3
    assert keys["mobile"]["request_count"] == 1
    assert keys["env"]["request_count"] == 0
    assert keys["web"]["last_used_at"] and keys["env"]["last_used_at"] is None
    # Only the start of the key is kept, never the key itself.
    assert keys["web"]["key_prefix"] == web[:8]
    assert web not in (env / "scans.db").read_bytes().decode("latin-1")

    by_key = [s["key_name"] for s in Store(env / "scans.db").recent(10, key="mobile")]
    assert by_key == ["mobile"]


def test_disabled_and_deleted_keys_are_refused(client):
    store = client.app.state.store
    key = store.create_key("partner")
    headers = {"X-API-Key": key}
    assert _upload(client, b"%PDF", headers=headers).status_code == 415

    store.set_key_disabled("partner", True)
    _assert_error(_upload(client, b"%PDF", headers=headers), 401, "unauthorized")
    store.set_key_disabled("partner", False)
    assert _upload(client, b"%PDF", headers=headers).status_code == 415

    store.delete_key("partner")
    _assert_error(_upload(client, b"%PDF", headers=headers), 401, "unauthorized")


def test_service_runs_on_database_keys_alone(env, monkeypatch):
    from pils_service.config import get_settings
    from pils_service.main import app

    store = Store(env / "scans.db")
    key = store.create_key("only")
    store.close()
    monkeypatch.delenv("PILS_SERVICE_API_KEY")
    get_settings.cache_clear()
    with TestClient(app) as keyed:
        assert _upload(keyed, b"%PDF", headers={"X-API-Key": key}).status_code == 415
        _assert_error(_upload(keyed, b"%PDF", headers=AUTH), 401, "unauthorized")
