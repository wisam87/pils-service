from __future__ import annotations

import asyncio

import httpx
import pytest

from pils_service import fetch

ALLOW = ["storage.example.com", "cdn.example.com"]
PUBLIC_IP = "93.184.216.34"
MAX = 1000


def _run(handler, url: str, resolved: dict[str, list[str]] | None = None, allow=ALLOW, max_bytes=MAX):
    resolved = resolved or {}
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    async def resolve(host: str) -> list[str]:
        return resolved.get(host, [PUBLIC_IP])

    async def go() -> bytes:
        async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as client:
            return await fetch.fetch_image(client, url, allow, max_bytes)

    original = fetch.resolve
    fetch.resolve = resolve
    try:
        return asyncio.run(go()), seen
    finally:
        fetch.resolve = original


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=b"image-bytes")


def test_download_connects_to_the_checked_address():
    data, seen = _run(_ok, "https://storage.example.com/r/a.jpg?sig=1")
    assert data == b"image-bytes"
    assert seen[0].url.host == PUBLIC_IP
    assert seen[0].url.raw_path == b"/r/a.jpg?sig=1"
    assert seen[0].headers["host"] == "storage.example.com"
    assert seen[0].extensions["sni_hostname"] == "storage.example.com"


@pytest.mark.parametrize(
    "url",
    [
        "http://storage.example.com/a.jpg",
        "ftp://storage.example.com/a.jpg",
        "https://evil.example.org/a.jpg",
        "https://storage.example.com.evil.org/a.jpg",
        "https://user:pass@storage.example.com/a.jpg",
        "https://storage.example.com:8443/a.jpg",
        "https://127.0.0.1/a.jpg",
        "not a url",
    ],
)
def test_rejected_urls(url):
    with pytest.raises(fetch.UrlNotAllowed):
        _run(_ok, url)


@pytest.mark.parametrize(
    "address", ["127.0.0.1", "10.0.0.5", "192.168.1.10", "172.16.0.1", "169.254.169.254", "::1", "fe80::1", "0.0.0.0"]
)
def test_private_addresses_are_rejected(address):
    with pytest.raises(fetch.UrlNotAllowed):
        _run(_ok, "https://storage.example.com/a.jpg", {"storage.example.com": [address]})


def test_any_private_address_among_several_is_rejected():
    with pytest.raises(fetch.UrlNotAllowed):
        _run(_ok, "https://storage.example.com/a.jpg", {"storage.example.com": [PUBLIC_IP, "10.0.0.5"]})


def test_empty_allowlist_disables_url_input():
    with pytest.raises(fetch.UrlNotAllowed):
        _run(_ok, "https://storage.example.com/a.jpg", allow=[])


def test_redirect_to_allowed_host_is_followed():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "storage.example.com":
            return httpx.Response(302, headers={"location": "https://cdn.example.com/b.jpg"})
        return httpx.Response(200, content=b"from-cdn")

    data, seen = _run(handler, "https://storage.example.com/a.jpg")
    assert data == b"from-cdn"
    assert [r.headers["host"] for r in seen] == ["storage.example.com", "cdn.example.com"]


@pytest.mark.parametrize(
    "location", ["https://evil.example.org/b.jpg", "http://storage.example.com/b.jpg", "https://169.254.169.254/latest"]
)
def test_redirect_to_disallowed_target_is_refused(location):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": location})

    with pytest.raises(fetch.UrlNotAllowed):
        _run(handler, "https://storage.example.com/a.jpg")


def test_redirect_to_host_resolving_privately_is_refused():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://cdn.example.com/b.jpg"})

    with pytest.raises(fetch.UrlNotAllowed):
        _run(handler, "https://storage.example.com/a.jpg", {"cdn.example.com": ["10.0.0.5"]})


def test_redirect_loop_fails():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://storage.example.com/a.jpg"})

    with pytest.raises(fetch.FetchFailed):
        _run(handler, "https://storage.example.com/a.jpg")


def test_oversized_download_by_header():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * (MAX + 1))

    with pytest.raises(fetch.TooLarge):
        _run(handler, "https://storage.example.com/a.jpg")


def test_oversized_download_while_streaming():
    async def body():
        for _ in range(20):
            yield b"x" * 100

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body())  # no content-length

    with pytest.raises(fetch.TooLarge):
        _run(handler, "https://storage.example.com/a.jpg")


def test_error_status_fails():
    with pytest.raises(fetch.FetchFailed):
        _run(lambda request: httpx.Response(500), "https://storage.example.com/a.jpg")


def test_connection_error_fails():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(fetch.FetchFailed):
        _run(handler, "https://storage.example.com/a.jpg")


# --- suffix allowlist entries ------------------------------------------------

SUFFIX_ALLOW = [".amazonaws.com", ".digitaloceanspaces.com", "cdn.example.com"]


@pytest.mark.parametrize(
    "host",
    [
        "receipts.s3.amazonaws.com",
        "receipts.s3.ap-south-1.amazonaws.com",
        "sgp1.digitaloceanspaces.com",
        "bucket.sgp1.cdn.digitaloceanspaces.com",
    ],
)
def test_suffix_entry_allows_subdomains(host):
    data, seen = _run(_ok, f"https://{host}/a.jpg", allow=SUFFIX_ALLOW)
    assert data == b"image-bytes"
    assert seen[0].headers["host"] == host


@pytest.mark.parametrize(
    "host",
    [
        "notamazonaws.com",            # the dot must be part of the match
        "evil-amazonaws.com",
        "amazonaws.com",               # the bare apex is not a storage host
        "amazonaws.com.evil.org",
        "s3.amazonaws.com.evil.org",
    ],
)
def test_suffix_entry_does_not_allow_lookalikes(host):
    with pytest.raises(fetch.UrlNotAllowed):
        _run(_ok, f"https://{host}/a.jpg", allow=SUFFIX_ALLOW)


def test_exact_entries_still_work_alongside_suffixes():
    data, _ = _run(_ok, "https://cdn.example.com/a.jpg", allow=SUFFIX_ALLOW)
    assert data == b"image-bytes"


def test_suffix_entry_still_refuses_private_addresses():
    with pytest.raises(fetch.UrlNotAllowed):
        _run(
            _ok,
            "https://receipts.s3.amazonaws.com/a.jpg",
            {"receipts.s3.amazonaws.com": ["169.254.169.254"]},
            allow=SUFFIX_ALLOW,
        )


def test_redirect_within_a_suffix_entry_is_followed():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "a.s3.amazonaws.com":
            return httpx.Response(302, headers={"location": "https://b.s3.amazonaws.com/b.jpg"})
        return httpx.Response(200, content=b"redirected")

    data, seen = _run(handler, "https://a.s3.amazonaws.com/a.jpg", allow=SUFFIX_ALLOW)
    assert data == b"redirected"
    assert [r.headers["host"] for r in seen] == ["a.s3.amazonaws.com", "b.s3.amazonaws.com"]
