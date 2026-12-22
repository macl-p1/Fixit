"""The runner's client for the app's internal job API (/api/internal/sandbox/).

Standard library only. The runner key goes only to the configured API origin: redirects are
never followed (a 3xx is an error) and environment proxies are ignored. Responses are capped.
Status codes map to what the runner should do next: 204 = nothing to do; 409/410 = the lease
is gone (``LeaseLost``); 401/403 = ``KeyRejected``; 404/400/413 = ``ApiError`` that
retrying won't fix; 429/5xx/network = ``ApiError(transient=True)``.
"""

import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from apps.sandbox_service.env_policy import (
    EnvRejected,
    WorkdirRejected,
    check_env,
    check_workdir,
)

MAX_RESPONSE_BYTES = 1_000_000
_LABEL = re.compile(r"^inv-\d+-run-\d+-attempt-\d+-(baseline|patched)$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class ApiError(Exception):
    def __init__(self, message: str, *, transient: bool) -> None:
        super().__init__(message)
        self.transient = transient


class KeyRejected(ApiError):
    """401/403: the server no longer accepts this runner key (revoked or wrong). L2: a job
    running under it is stopped; nothing it produces could be posted anyway."""


class LeaseLost(Exception):
    """The server no longer recognises this lease (finished, expired or re-claimed)."""


@dataclass(frozen=True)
class HttpResult:
    status: int
    body: bytes


Transport = Callable[[str, str, dict[str, str], bytes | None, float], HttpResult]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def urllib_transport(
    method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
) -> HttpResult:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)  # noqa: S310
    try:
        with _OPENER.open(request, timeout=timeout) as resp:
            data = resp.read(MAX_RESPONSE_BYTES + 1)
            return HttpResult(resp.status, data)
    except urllib.error.HTTPError as exc:
        data = exc.read(MAX_RESPONSE_BYTES + 1) if exc.fp else b""
        exc.close()
        return HttpResult(exc.code, data)
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ApiError(f"job API unreachable: {type(reason).__name__}", transient=True) from None


@dataclass(frozen=True)
class Claim:
    run_id: int
    lease: str = field(repr=False)
    label: str
    check: list[str]
    install: list[list[str]]
    known_failures: list[str] | None
    archive_url: str = field(repr=False)
    archive_sha256: str
    archive_size_bytes: int
    lease_expires_at: str = ""
    env: dict[str, str] = field(default_factory=dict)
    workdir: str = ""


def _str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def parse_claim(data: Any) -> Claim:
    def bad(why: str) -> ApiError:
        return ApiError(f"malformed claim: {why}", transient=False)

    if not isinstance(data, dict):
        raise bad("not an object")
    run_id = data.get("run_id")
    if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0:
        raise bad("run_id")
    lease, url = data.get("lease"), data.get("archive_url")
    if not isinstance(lease, str) or not 1 <= len(lease) <= 128:
        raise bad("lease")
    if not isinstance(url, str) or not url or len(url) > 4096:
        raise bad("archive_url")
    label = data.get("label")
    if not isinstance(label, str) or not _LABEL.match(label):
        raise bad("label")
    check, install, known = data.get("check"), data.get("install"), data.get("known_failures")
    if not isinstance(check, list) or not _str_list(check):
        raise bad("check")
    if not isinstance(install, list) or not all(_str_list(c) for c in install):
        raise bad("install")
    if known is not None and not _str_list(known):
        raise bad("known_failures")
    try:
        env = check_env(data.get("env", {}))
    except EnvRejected:
        raise bad("env") from None
    try:
        workdir = check_workdir(data.get("workdir", ""))
    except WorkdirRejected:
        raise bad("workdir") from None
    sha, size = data.get("archive_sha256"), data.get("archive_size_bytes")
    if not isinstance(sha, str) or not _SHA256.match(sha):
        raise bad("archive_sha256")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise bad("archive_size_bytes")
    expires = data.get("lease_expires_at", "")
    return Claim(
        run_id=run_id,
        lease=lease,
        label=label,
        check=list(check),
        install=[list(c) for c in install],
        known_failures=None if known is None else list(known),
        archive_url=url,
        archive_sha256=sha,
        archive_size_bytes=size,
        lease_expires_at=expires if isinstance(expires, str) else "",
        env=env,
        workdir=workdir,
    )


class RunnerApi:
    PREFIX = "/api/internal/sandbox/"

    def __init__(
        self,
        base_url: str,
        key: str,
        *,
        transport: Transport = urllib_transport,
        timeout: float = 30,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._key = key
        self.transport = transport
        self.timeout = timeout

    def __repr__(self) -> str:
        return f"RunnerApi({self.base_url!r})"

    def _post(self, path: str, payload: dict[str, Any] | None) -> HttpResult:
        body = None if payload is None else json.dumps(payload).encode()
        headers = {"Authorization": f"Bearer {self._key}", "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        result = self.transport(
            "POST", f"{self.base_url}{self.PREFIX}{path}", headers, body, self.timeout
        )
        if len(result.body) > MAX_RESPONSE_BYTES:
            raise ApiError("job API response too large", transient=False)
        return result

    @staticmethod
    def _raise_for(result: HttpResult, action: str, *, lease: bool) -> None:
        status = result.status
        if lease and status in (409, 410):
            raise LeaseLost(f"{action}: lease no longer valid ({status})")
        if 300 <= status < 400:
            raise ApiError(f"{action}: redirect ({status}) refused", transient=False)
        if status in (401, 403):
            raise KeyRejected(f"{action}: runner key rejected ({status})", transient=False)
        if status == 404:
            raise ApiError(f"{action}: job API not found or off ({status})", transient=False)
        if status == 429 or status >= 500:
            raise ApiError(f"{action}: server busy or failing ({status})", transient=True)
        raise ApiError(f"{action}: request rejected ({status})", transient=False)

    def _json(self, result: HttpResult) -> Any:
        try:
            return json.loads(result.body)
        except ValueError:
            raise ApiError("job API sent invalid JSON", transient=False) from None

    def claim(self) -> Claim | None:
        result = self._post("claim/", None)
        if result.status == 204:
            return None
        if result.status != 200:
            self._raise_for(result, "claim", lease=False)
        return parse_claim(self._json(result))

    def heartbeat(self, claim: Claim) -> None:
        result = self._post("heartbeat/", {"run_id": claim.run_id, "lease": claim.lease})
        if result.status != 200:
            self._raise_for(result, "heartbeat", lease=True)

    def release(self, claim: Claim) -> None:
        """M2: hand the run back to the queue (this runner is stopping)."""
        result = self._post("release/", {"run_id": claim.run_id, "lease": claim.lease})
        if result.status not in (200, 204):
            self._raise_for(result, "release", lease=True)

    def post_result(self, claim: Claim, payload: dict[str, Any]) -> str:
        result = self._post(
            "result/", {"run_id": claim.run_id, "lease": claim.lease, "result": payload}
        )
        if result.status != 200:
            self._raise_for(result, "result", lease=True)
        status = self._json(result).get("status") if result.body else None
        return status if isinstance(status, str) else ""
