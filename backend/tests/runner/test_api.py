"""Phase 6.3 S4: the runner's client for the internal job API.

It sends the runner key only to the configured API origin, never follows redirects (so the
key can't be forwarded elsewhere), caps response sizes, checks the claim's shape, and maps
statuses to what the runner does next: 204 nothing to do, 409/410 lease lost, 401/403/404
stop and complain, 429/5xx/network try again later.
"""

import http.server
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from sandbox_runner.api import (
    ApiError,
    Claim,
    HttpResult,
    KeyRejected,
    LeaseLost,
    RunnerApi,
    urllib_transport,
)

KEY = "0123456789abcdef." + "s" * 43
SHA = "a" * 64
CLAIM_BODY = {
    "run_id": 7,
    "lease": "L" * 43,
    "lease_expires_at": "2026-12-21T12:00:00Z",
    "label": "inv-3-run-1-attempt-1-baseline",
    "check": ["pytest", "-q"],
    "install": [["python", "-m", "venv", "/deps/venv"]],
    "known_failures": None,
    "archive_url": "https://api.example.test/api/internal/sandbox/archive/?t=TOKEN",
    "archive_sha256": SHA,
    "archive_size_bytes": 1024,
}


class FakeTransport:
    def __init__(self, *responses: HttpResult) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
    ) -> HttpResult:
        self.requests.append({"method": method, "url": url, "headers": headers, "body": body})
        return self.responses.pop(0)


def ok(body: Any, status: int = 200) -> HttpResult:
    return HttpResult(status, json.dumps(body).encode())


def api(*responses: HttpResult) -> tuple[RunnerApi, FakeTransport]:
    transport = FakeTransport(*responses)
    return RunnerApi("https://api.example.test", KEY, transport=transport), transport


def test_claim_request_and_parse() -> None:
    client, transport = api(ok(CLAIM_BODY))
    claim = client.claim()
    assert isinstance(claim, Claim) and claim.run_id == 7
    req = transport.requests[0]
    assert req["method"] == "POST"
    assert req["url"] == "https://api.example.test/api/internal/sandbox/claim/"
    assert req["headers"]["Authorization"] == f"Bearer {KEY}"
    assert "Cookie" not in req["headers"]


def test_claim_repr_hides_the_lease_and_url() -> None:
    client, _ = api(ok(CLAIM_BODY))
    claim = client.claim()
    assert claim is not None
    text = repr(claim) + str(claim)
    assert "L" * 43 not in text and "TOKEN" not in text and "7" in text


def test_nothing_to_do() -> None:
    client, _ = api(HttpResult(204, b""))
    assert client.claim() is None


@pytest.mark.parametrize(
    "change",
    [
        {"run_id": "7"},
        {"run_id": True},
        {"lease": ""},
        {"archive_sha256": "xyz"},
        {"archive_size_bytes": -1},
        {"archive_url": 5},
        {"label": "rm -rf /"},
        {"check": "pytest -q"},
        {"install": [["ok"], "bad"]},
        {"known_failures": "t.py::x"},
        {"env": ["X=1"]},
        {"env": {"PATH": "/evil"}},
        {"env": {"LD_PRELOAD": "/tmp/x.so"}},
        {"env": {"https_proxy": "http://evil:1"}},
        {"env": {"X": "${{ secrets.Y }}"}},
        {"env": {"X": 1}},
        {"workdir": "../x"},
        {"workdir": "/etc"},
        {"workdir": 3},
    ],
)
def test_malformed_claim(change: dict[str, Any]) -> None:
    client, _ = api(ok(CLAIM_BODY | change))
    with pytest.raises(ApiError) as info:
        client.claim()
    assert not info.value.transient


def test_claim_env_is_parsed_and_defaults_to_empty() -> None:
    client, _ = api(ok(CLAIM_BODY | {"env": {"INVOICE_CURRENCY": "EUR"}}))
    claim = client.claim()
    assert claim is not None and claim.env == {"INVOICE_CURRENCY": "EUR"}
    client, _ = api(ok(CLAIM_BODY))
    claim = client.claim()
    assert claim is not None and claim.env == {}


def test_claim_workdir_is_parsed_and_defaults_to_the_repo_root() -> None:
    client, _ = api(ok(CLAIM_BODY | {"workdir": "tests"}))
    claim = client.claim()
    assert claim is not None and claim.workdir == "tests"
    client, _ = api(ok(CLAIM_BODY))
    claim = client.claim()
    assert claim is not None and claim.workdir == ""


def test_missing_claim_field() -> None:
    body = dict(CLAIM_BODY)
    del body["archive_url"]
    client, _ = api(ok(body))
    with pytest.raises(ApiError):
        client.claim()


@pytest.mark.parametrize(
    ("status", "transient"),
    [
        (401, False),
        (403, False),
        (404, False),
        (302, False),
        (429, True),
        (500, True),
        (502, True),
        (503, True),
    ],
)
def test_claim_errors(status: int, transient: bool) -> None:
    client, _ = api(HttpResult(status, b"{}"))
    with pytest.raises(ApiError) as info:
        client.claim()
    assert info.value.transient is transient
    assert KEY not in str(info.value)


def test_heartbeat() -> None:
    client, transport = api(ok(CLAIM_BODY), ok({"lease_expires_at": "x"}))
    claim = client.claim()
    assert claim is not None
    client.heartbeat(claim)
    req = transport.requests[1]
    assert req["url"].endswith("/api/internal/sandbox/heartbeat/")
    assert json.loads(req["body"]) == {"run_id": 7, "lease": "L" * 43}


@pytest.mark.parametrize("status", [409, 410])
def test_lease_lost(status: int) -> None:
    client, _ = api(ok(CLAIM_BODY), HttpResult(status, b"{}"), HttpResult(status, b"{}"))
    claim = client.claim()
    assert claim is not None
    with pytest.raises(LeaseLost):
        client.heartbeat(claim)
    with pytest.raises(LeaseLost):
        client.post_result(claim, {"phase": "setup"})


def test_post_result() -> None:
    client, transport = api(ok(CLAIM_BODY), ok({"status": "finished"}))
    claim = client.claim()
    assert claim is not None
    assert client.post_result(claim, {"phase": "test"}) == "finished"
    body = json.loads(transport.requests[1]["body"])
    assert body == {"run_id": 7, "lease": "L" * 43, "result": {"phase": "test"}}


@pytest.mark.parametrize("status", [400, 413])
def test_rejected_result_is_not_retried(status: int) -> None:
    client, _ = api(ok(CLAIM_BODY), HttpResult(status, b'{"detail": "bad"}'))
    claim = client.claim()
    assert claim is not None
    with pytest.raises(ApiError) as info:
        client.post_result(claim, {})
    assert not info.value.transient


def test_base_url_with_trailing_slash() -> None:
    transport = FakeTransport(HttpResult(204, b""))
    RunnerApi("https://api.example.test/", KEY, transport=transport).claim()
    assert transport.requests[0]["url"] == "https://api.example.test/api/internal/sandbox/claim/"


# --- the real urllib transport -------------------------------------------------------------------


class Recorder(http.server.BaseHTTPRequestHandler):
    seen: list[tuple[str, str | None]] = []  # noqa: RUF012
    mode = "redirect"

    def do_POST(self) -> None:
        Recorder.seen.append((self.path, self.headers.get("Authorization")))
        if Recorder.mode == "redirect":
            self.send_response(307)
            self.send_header("Location", "http://127.0.0.1:9/steal")
            self.end_headers()
        else:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{" + b" " * 3_000_000 + b"}")

    def log_message(self, *args: Any) -> None:
        pass


@contextmanager
def server() -> Iterator[str]:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_redirect_is_not_followed_and_key_not_forwarded() -> None:
    Recorder.seen, Recorder.mode = [], "redirect"
    with server() as base:
        client = RunnerApi(base, KEY, transport=urllib_transport)
        with pytest.raises(ApiError, match="redirect"):
            client.claim()
    assert Recorder.seen == [("/api/internal/sandbox/claim/", f"Bearer {KEY}")]


def test_oversized_response_is_refused() -> None:
    Recorder.seen, Recorder.mode = [], "big"
    with server() as base:
        client = RunnerApi(base, KEY, transport=urllib_transport)
        with pytest.raises(ApiError, match="too large"):
            client.claim()


def test_unreachable_api_is_transient() -> None:
    client = RunnerApi("http://127.0.0.1:9", KEY, transport=urllib_transport, timeout=2)
    with pytest.raises(ApiError) as info:
        client.claim()
    assert info.value.transient


# --- M2: release; L2: a rejected key -----------------------------------------------------------


def test_release() -> None:
    client, transport = api(ok(CLAIM_BODY), HttpResult(204, b""))
    claim = client.claim()
    assert claim is not None
    client.release(claim)
    req = transport.requests[1]
    assert req["url"].endswith("/api/internal/sandbox/release/")
    assert json.loads(req["body"]) == {"run_id": 7, "lease": "L" * 43}


@pytest.mark.parametrize("status", [409, 410])
def test_release_of_a_lost_lease(status: int) -> None:
    client, _ = api(ok(CLAIM_BODY), HttpResult(status, b"{}"))
    claim = client.claim()
    assert claim is not None
    with pytest.raises(LeaseLost):
        client.release(claim)


@pytest.mark.parametrize("status", [401, 403])
def test_a_rejected_key_is_its_own_error(status: int) -> None:
    client, _ = api(ok(CLAIM_BODY), HttpResult(status, b"{}"), HttpResult(status, b"{}"))
    claim = client.claim()
    assert claim is not None
    with pytest.raises(KeyRejected) as exc:
        client.heartbeat(claim)
    assert isinstance(exc.value, ApiError) and not exc.value.transient  # still an ApiError
    with pytest.raises(KeyRejected):
        client.release(claim)
