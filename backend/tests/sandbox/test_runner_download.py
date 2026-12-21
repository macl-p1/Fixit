"""Phase 6.3 S3: the runner's archive downloader (no Django; S4's runner uses it as is).

It only fetches from allowlisted origins, never follows redirects, refuses anything bigger
than the claim says (or than its own cap) before and while reading, and returns the bytes
only if their size and SHA-256 match the claim. Error messages never contain the URL, whose
query string is the credential.
"""

import hashlib
import http.server
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from apps.sandbox_service.archive_download import (
    DownloadError,
    HttpResponse,
    download_archive,
    urllib_transport,
)

DATA = b"x" * 1000
SHA = hashlib.sha256(DATA).hexdigest()
ORIGINS = ["https://api.example.test", "http://testserver"]
URL = "https://api.example.test/api/internal/sandbox/archive/?t=SECRET-TOKEN"


class FakeTransport:
    def __init__(self, status: int = 200, body: bytes = DATA, headers: Any = None) -> None:
        self.status = status
        self.body = body
        self.headers = {"Content-Length": str(len(body))} if headers is None else headers
        self.calls: list[str] = []

    def __call__(self, url: str, timeout: float) -> HttpResponse:
        self.calls.append(url)
        chunks = [self.body[i : i + 100] for i in range(0, len(self.body), 100)]
        return HttpResponse(self.status, self.headers, iter(chunks))


def fetch(transport: Any, url: str = URL, **kw: Any) -> bytes:
    args: dict[str, Any] = {
        "sha256": SHA,
        "size": len(DATA),
        "allowed_origins": ORIGINS,
        "max_bytes": 10_000,
        "transport": transport,
    }
    args.update(kw)
    return download_archive(url, **args)


def refused(transport: Any, match: str, url: str = URL, **kw: Any) -> DownloadError:
    with pytest.raises(DownloadError, match=match) as info:
        fetch(transport, url, **kw)
    assert "SECRET-TOKEN" not in str(info.value)
    assert url not in str(info.value)
    return info.value


def test_downloads_and_verifies() -> None:
    transport = FakeTransport()
    assert fetch(transport) == DATA
    assert transport.calls == [URL]


def test_sha256_mismatch() -> None:
    refused(FakeTransport(body=b"y" * 1000), "SHA-256")


def test_shorter_than_claimed() -> None:
    refused(FakeTransport(body=DATA[:-1], headers={}), "size")


def test_longer_than_claimed_stops_reading() -> None:
    reads: list[int] = []

    def endless(url: str, timeout: float) -> HttpResponse:
        def chunks() -> Iterator[bytes]:
            while True:
                reads.append(1)
                yield b"z" * 100

        return HttpResponse(200, {}, chunks())

    refused(endless, "longer")
    assert len(reads) <= 12  # stopped just past the claimed size


def test_content_length_must_match() -> None:
    refused(FakeTransport(headers={"Content-Length": "999999"}), "Content-Length")
    refused(FakeTransport(headers={"Content-Length": "abc"}), "Content-Length")


def test_claimed_size_over_cap_is_refused_before_any_request() -> None:
    transport = FakeTransport()
    refused(transport, "cap", size=20_000)
    assert transport.calls == []


@pytest.mark.parametrize("size", [0, -1])
def test_nonsense_size_refused(size: int) -> None:
    refused(FakeTransport(), "size", size=size)


@pytest.mark.parametrize("sha", ["", "abc", "Z" * 64, SHA.upper() + "0"])
def test_nonsense_sha_refused(sha: str) -> None:
    refused(FakeTransport(), "SHA-256", sha256=sha)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirects_are_refused(status: int) -> None:
    refused(
        FakeTransport(status=status, headers={"Location": "http://169.254.169.254/"}), "redirect"
    )


@pytest.mark.parametrize("status", [403, 404, 409, 410, 500])
def test_errors_are_refused(status: int) -> None:
    refused(FakeTransport(status=status), str(status))


@pytest.mark.parametrize(
    "url",
    [
        "http://api.example.test/archive?t=SECRET-TOKEN",  # https origin only allowed
        "https://api.example.test:8443/archive?t=SECRET-TOKEN",  # other port
        "https://evil.test/archive?t=SECRET-TOKEN",
        "https://api.example.test.evil.test/archive?t=SECRET-TOKEN",
        "https://user:pw@api.example.test/archive?t=SECRET-TOKEN",
        "https://169.254.169.254/latest/meta-data?t=SECRET-TOKEN",
        "file:///etc/passwd?t=SECRET-TOKEN",
        "ftp://api.example.test/x?t=SECRET-TOKEN",
        "//api.example.test/archive?t=SECRET-TOKEN",
        "https://api.example.test/archive?t=SECRET-TOKEN#frag",
    ],
)
def test_only_allowlisted_origins(url: str) -> None:
    transport = FakeTransport()
    refused(transport, "not allowed", url=url)
    assert transport.calls == []


def test_origin_match_ignores_case_and_default_port() -> None:
    assert fetch(FakeTransport(), "HTTPS://API.example.test:443/a?t=SECRET-TOKEN") == DATA


def test_no_origins_means_nothing_allowed() -> None:
    refused(FakeTransport(), "not allowed", allowed_origins=[])


# --- the real urllib transport, against a local HTTP server -------------------------------------


@contextmanager
def local_server(handler: type[http.server.BaseHTTPRequestHandler]) -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


class Redirecting(http.server.BaseHTTPRequestHandler):
    hits: list[str] = []  # noqa: RUF012

    def do_GET(self) -> None:
        Redirecting.hits.append(self.path)
        if self.path.startswith("/target"):
            self.send_response(200)
            self.send_header("Content-Length", str(len(DATA)))
            self.end_headers()
            self.wfile.write(DATA)
            return
        self.send_response(302)
        self.send_header("Location", "/target")
        self.end_headers()

    def log_message(self, *args: Any) -> None:
        pass


class Serving(http.server.BaseHTTPRequestHandler):
    body = DATA

    def do_GET(self) -> None:
        self.send_response(200)
        self.end_headers()  # no Content-Length: the downloader must count
        self.wfile.write(Serving.body)

    def log_message(self, *args: Any) -> None:
        pass


def test_urllib_transport_does_not_follow_redirects() -> None:
    Redirecting.hits = []
    with local_server(Redirecting) as origin, pytest.raises(DownloadError, match="redirect"):
        download_archive(
            f"{origin}/start?t=SECRET-TOKEN",
            sha256=SHA,
            size=len(DATA),
            allowed_origins=[origin],
            max_bytes=10_000,
            transport=urllib_transport,
        )
    assert Redirecting.hits == ["/start?t=SECRET-TOKEN"]


def test_urllib_transport_end_to_end() -> None:
    Serving.body = DATA
    with local_server(Serving) as origin:
        got = download_archive(
            f"{origin}/a?t=SECRET-TOKEN",
            sha256=SHA,
            size=len(DATA),
            allowed_origins=[origin],
            max_bytes=10_000,
            transport=urllib_transport,
        )
    assert got == DATA


def test_urllib_transport_oversized_stream() -> None:
    Serving.body = DATA * 50
    with local_server(Serving) as origin, pytest.raises(DownloadError, match="longer"):
        download_archive(
            f"{origin}/a?t=SECRET-TOKEN",
            sha256=SHA,
            size=len(DATA),
            allowed_origins=[origin],
            max_bytes=10_000,
            transport=urllib_transport,
        )
