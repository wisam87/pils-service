"""Safe download of an image URL.

HTTPS only, allowlisted hosts only, no private addresses, redirects re-checked
at every hop. An allowlist entry is an exact hostname, or a suffix when it
starts with a dot. The connection is made to the address that was checked, so a
hostname cannot resolve to something else between the check and the request.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urljoin, urlsplit

import httpx

FETCH_TIMEOUT_SECONDS = 5.0
_MAX_REDIRECTS = 3


class UrlNotAllowed(Exception):
    pass


class FetchFailed(Exception):
    pass


class TooLarge(Exception):
    pass


def new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=FETCH_TIMEOUT_SECONDS,
        follow_redirects=False,
        limits=httpx.Limits(max_keepalive_connections=20, keepalive_expiry=60),
    )


async def resolve(host: str) -> list[str]:
    """IP addresses for a hostname. Separate so tests can replace it."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


def host_allowed(host: str, allowlist: list[str]) -> bool:
    """Whether a hostname matches the allowlist.

    An entry is either an exact hostname (`storage.example.com`), or a suffix
    when it starts with a dot: `.amazonaws.com` matches
    `bucket.s3.ap-south-1.amazonaws.com` but not `notamazonaws.com`, because the
    dot has to be part of the match. Needed because S3 and R2 hostnames are
    per-bucket, so there is no finite set of exact names to list.
    """
    for entry in allowlist:
        if entry.startswith("."):
            if host.endswith(entry):
                return True
        elif host == entry:
            return True
    return False


async def _checked_address(url: str, allowlist: list[str]) -> tuple[str, str, str]:
    """Validate a URL. Returns (host, address to connect to, path with query)."""
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise UrlNotAllowed("Only https URLs are allowed.")
    host = (parts.hostname or "").lower()
    if not host or parts.username or parts.password:
        raise UrlNotAllowed("URL is not valid.")
    if parts.port not in (None, 443):
        raise UrlNotAllowed("Only port 443 is allowed.")
    if not host_allowed(host, allowlist):
        raise UrlNotAllowed("URL host is not in the allowlist.")
    try:
        addresses = await resolve(host)
    except OSError as exc:
        raise FetchFailed("Host could not be resolved.") from exc
    if not addresses:
        raise FetchFailed("Host could not be resolved.")
    for address in addresses:
        if not ipaddress.ip_address(address).is_global:
            raise UrlNotAllowed("URL host resolves to a non-public address.")
    address = next((a for a in addresses if ":" not in a), addresses[0])
    path = parts.path or "/"
    if parts.query:
        path += f"?{parts.query}"
    return host, address, path


async def fetch_image(
    client: httpx.AsyncClient, url: str, allowlist: list[str], max_bytes: int
) -> bytes:
    if not allowlist:
        raise UrlNotAllowed("URL input is disabled.")
    try:
        async with asyncio.timeout(FETCH_TIMEOUT_SECONDS):
            return await _fetch(client, url, allowlist, max_bytes)
    except TimeoutError as exc:
        raise FetchFailed("Download timed out.") from exc
    except httpx.HTTPError as exc:
        raise FetchFailed("Download failed.") from exc


async def _fetch(client: httpx.AsyncClient, url: str, allowlist: list[str], max_bytes: int) -> bytes:
    for _ in range(_MAX_REDIRECTS + 1):
        host, address, path = await _checked_address(url, allowlist)
        literal = f"[{address}]" if ":" in address else address
        request = client.build_request(
            "GET",
            f"https://{literal}{path}",
            headers={"Host": host},
            extensions={"sni_hostname": host},
        )
        response = await client.send(request, stream=True)
        try:
            if response.is_redirect:
                location = response.headers.get("location")
                if not location:
                    raise FetchFailed("Redirect without a location.")
                url = urljoin(url, location)
                continue
            if response.status_code != 200:
                raise FetchFailed(f"Image host answered {response.status_code}.")
            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise TooLarge()
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > max_bytes:
                    raise TooLarge()
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            await response.aclose()
    raise FetchFailed("Too many redirects.")
