"""Downloading a claimed run's workspace archive (Phase 6.3 S3). Standard library only: the
sandbox-runner (S4) uses this without Django.

The URL comes from the claim. It's still checked here, because the runner must never be
pointed somewhere else (SSRF):
- only exact allowlisted origins (scheme, host, port), no user info, no fragment;
- no redirects, ever, and no proxies from the environment;
- the claimed size must be within the runner's own cap before anything is requested, a
  Content-Length must match it, and reading stops one byte past it;
- the bytes are returned only if their size and SHA-256 match the claim. Nothing is extracted
  here; callers extract only what this returns.
Errors never include the URL: its query string is the credential.
"""

import hashlib
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

CHUNK = 64 * 1024
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_DEFAULT_PORTS = {"http": 80, "https": 443}


class DownloadError(Exception):
    """The archive can't be used. The message never contains the URL."""


@dataclass
class HttpResponse:
    status: int
    headers: Mapping[str, str]
    body: Iterable[bytes]
    close: Callable[[], None] = lambda: None


Transport = Callable[[str, float], HttpResponse]


def _origin(url: str) -> tuple[str, str, int] | None:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None or parts.fragment:
        return None
    return scheme, parts.hostname.lower(), port or _DEFAULT_PORTS[scheme]


def _allowed(url: str, allowed_origins: Iterable[str]) -> bool:
    origin = _origin(url)
    return origin is not None and any(origin == _origin(o) for o in allowed_origins)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # urllib then raises HTTPError with the 3xx status


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def urllib_transport(url: str, timeout: float) -> HttpResponse:
    request = urllib.request.Request(url, method="GET")  # noqa: S310 - origin checked by caller
    try:
        resp = _OPENER.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        exc.close()
        return HttpResponse(exc.code, dict(exc.headers or {}), iter(()))
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise DownloadError(f"archive download failed: {type(reason).__name__}") from None

    def chunks() -> Iterator[bytes]:
        while chunk := resp.read(CHUNK):
            yield chunk

    return HttpResponse(resp.status, dict(resp.headers), chunks(), resp.close)


def download_archive(
    url: str,
    *,
    sha256: str,
    size: int,
    allowed_origins: Iterable[str],
    max_bytes: int,
    transport: Transport = urllib_transport,
    timeout: float = 60.0,
) -> bytes:
    """The archive's bytes, verified against the claim, or DownloadError."""
    if not isinstance(sha256, str) or not _SHA256.match(sha256):
        raise DownloadError("the claim's SHA-256 is not a SHA-256")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise DownloadError("the claim's size is not a positive integer")
    if size > max_bytes:
        raise DownloadError(f"the claimed archive ({size} bytes) is over the cap ({max_bytes})")
    if not _allowed(url, allowed_origins):
        raise DownloadError("archive URL is not allowed (origin not on the allowlist)")

    resp = transport(url, timeout)
    try:
        if 300 <= resp.status < 400:
            raise DownloadError(f"archive download refused: redirect ({resp.status}) not followed")
        if resp.status != 200:
            raise DownloadError(f"archive download failed: HTTP {resp.status}")
        length = {k.lower(): v for k, v in resp.headers.items()}.get("content-length")
        if length is not None and (not length.isdigit() or int(length) != size):
            raise DownloadError("archive Content-Length doesn't match the claim")
        digest = hashlib.sha256()
        received = bytearray()
        for chunk in resp.body:
            received += chunk
            if len(received) > size:
                raise DownloadError("archive is longer than the claim says; stopped reading")
            digest.update(chunk)
    finally:
        resp.close()
    if len(received) != size:
        raise DownloadError(f"archive size {len(received)} doesn't match the claim ({size})")
    if digest.hexdigest() != sha256:
        raise DownloadError("archive SHA-256 doesn't match the claim")
    return bytes(received)
