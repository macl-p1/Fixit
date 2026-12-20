"""GitHub App client (SPEC §3.2, §9).

- Authenticates as the App with a short-lived RS256 JWT, then as an installation with a
  1-hour token cached in memory. Tokens are never stored, logged or put in exceptions.
- Talks only to allowlisted HTTPS hosts. Redirects (logs, tarballs) are followed by hand,
  checked against the allowlist, and requested *without* the Authorization header.
- Downloads are size-capped.
"""

import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
import jwt

API = "https://api.github.com"
API_VERSION = "2022-11-28"
USER_AGENT = "buildfix-ai"

_EXACT_HOSTS = {"api.github.com", "codeload.github.com"}
_HOST_SUFFIXES = (
    ".actions.githubusercontent.com",
    ".githubusercontent.com",
    ".blob.core.windows.net",
)
_REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_LINK_NEXT = re.compile(r'<([^>]+)>;\s*rel="next"')

DEFAULT_MAX_LOG_BYTES = 5 * 1024 * 1024
DEFAULT_MAX_TARBALL_BYTES = 100 * 1024 * 1024


class GitHubError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class GitHubNotFound(GitHubError):
    """404/410: missing, inaccessible, or (for logs) expired."""


@dataclass(frozen=True)
class InstallationInfo:
    id: int
    account_login: str
    account_type: str


@dataclass(frozen=True)
class RepositoryInfo:
    id: int
    name: str
    full_name: str
    default_branch: str


@dataclass(frozen=True)
class WorkflowRun:
    id: int
    name: str
    head_branch: str
    head_sha: str
    run_attempt: int
    status: str
    conclusion: str | None
    event: str
    actor_login: str
    is_from_fork: bool


@dataclass(frozen=True)
class Job:
    id: int
    name: str
    conclusion: str | None


def host_allowed(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and (host in _EXACT_HOSTS or host.endswith(_HOST_SUFFIXES))


def _check_repo(full_name: str) -> str:
    if not _REPO_NAME.match(full_name) or ".." in full_name:
        raise ValueError(f"invalid repository name: {full_name!r}")
    return full_name


class GitHubAppAuth:
    def __init__(self, app_id: str, private_key: str, http: httpx.Client) -> None:
        self.app_id = app_id
        self._private_key = private_key
        self._http = http
        self._tokens: dict[int, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def app_jwt(self) -> str:
        now = int(time.time())
        claims = {"iat": now - 60, "exp": now + 540, "iss": self.app_id}
        return jwt.encode(claims, self._private_key, algorithm="RS256")

    def installation_token(self, installation_id: int) -> str:
        with self._lock:
            cached = self._tokens.get(installation_id)
            if cached and cached[1] - time.time() > 600:
                return cached[0]
            response = self._http.post(
                f"{API}/app/installations/{installation_id}/access_tokens",
                headers=_headers(self.app_jwt()),
                timeout=30,
            )
            _raise_for_status(response, "creating installation token")
            body = response.json()
            expires = datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00")).timestamp()
            self._tokens[installation_id] = (body["token"], expires)
            return str(body["token"])


def _headers(token: str | None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": USER_AGENT,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _raise_for_status(response: httpx.Response, action: str) -> None:
    if response.is_success:
        return
    try:
        message = str(response.json().get("message", ""))[:200]
    except ValueError:
        message = ""
    text = f"GitHub API error {response.status_code} while {action}: {message}".rstrip(": ")
    if response.status_code in (404, 410):
        raise GitHubNotFound(text, response.status_code)
    raise GitHubError(text, response.status_code)


class GitHubClient:
    def __init__(
        self,
        auth: GitHubAppAuth,
        *,
        http: httpx.Client | None = None,
        max_log_bytes: int = DEFAULT_MAX_LOG_BYTES,
        max_tarball_bytes: int = DEFAULT_MAX_TARBALL_BYTES,
    ) -> None:
        self.auth = auth
        self.http = http or httpx.Client(timeout=60)
        self.max_log_bytes = max_log_bytes
        self.max_tarball_bytes = max_tarball_bytes

    # -- metadata -----------------------------------------------------------------------------

    def get_repo_installation(self, full_name: str) -> InstallationInfo:
        body = self._get_json(f"/repos/{_check_repo(full_name)}/installation", self.auth.app_jwt())
        account = body.get("account") or {}
        return InstallationInfo(
            int(body["id"]), str(account.get("login", "")), str(account.get("type", ""))
        )

    def get_repository(self, installation_id: int, full_name: str) -> RepositoryInfo:
        body = self._get_json(f"/repos/{_check_repo(full_name)}", self._token(installation_id))
        return RepositoryInfo(
            int(body["id"]), str(body["name"]), str(body["full_name"]), str(body["default_branch"])
        )

    def get_workflow_run(self, installation_id: int, full_name: str, run_id: int) -> WorkflowRun:
        body = self._get_json(
            f"/repos/{_check_repo(full_name)}/actions/runs/{int(run_id)}",
            self._token(installation_id),
        )
        repo_id = (body.get("repository") or {}).get("id")
        head_repo_id = (body.get("head_repository") or {}).get("id")
        actor = body.get("triggering_actor") or body.get("actor") or {}
        return WorkflowRun(
            id=int(body["id"]),
            name=str(body.get("name") or ""),
            head_branch=str(body.get("head_branch") or ""),
            head_sha=str(body["head_sha"]),
            run_attempt=int(body.get("run_attempt") or 1),
            status=str(body.get("status") or ""),
            conclusion=body.get("conclusion"),
            event=str(body.get("event") or ""),
            actor_login=str(actor.get("login", "")),
            is_from_fork=head_repo_id is not None and head_repo_id != repo_id,
        )

    def list_failed_jobs(self, installation_id: int, full_name: str, run_id: int) -> list[Job]:
        token = self._token(installation_id)
        url: str | None = (
            f"{API}/repos/{_check_repo(full_name)}/actions/runs/{int(run_id)}/jobs"
            "?filter=latest&per_page=100"
        )
        jobs: list[Job] = []
        pages = 0
        while url and pages < 10:
            response = self._request(url, token)
            _raise_for_status(response, "listing jobs")
            for job in response.json().get("jobs", []):
                if job.get("conclusion") in ("failure", "timed_out"):
                    jobs.append(
                        Job(int(job["id"]), str(job.get("name", "")), job.get("conclusion"))
                    )
            match = _LINK_NEXT.search(response.headers.get("Link", ""))
            url = match.group(1) if match else None
            pages += 1
        return jobs

    # -- downloads ----------------------------------------------------------------------------

    def download_job_log(self, installation_id: int, full_name: str, job_id: int) -> str:
        url = f"{API}/repos/{_check_repo(full_name)}/actions/jobs/{int(job_id)}/logs"
        data, truncated = self._download(
            url, self._token(installation_id), self.max_log_bytes, keep="tail"
        )
        text = data.decode("utf-8", errors="replace")
        if truncated:
            return f"[log truncated: kept last {self.max_log_bytes} bytes]\n" + text
        return text

    def download_tarball(self, installation_id: int, full_name: str, sha: str) -> bytes:
        if not re.fullmatch(r"[0-9a-f]{7,40}", sha):
            raise ValueError(f"invalid commit SHA: {sha!r}")
        url = f"{API}/repos/{_check_repo(full_name)}/tarball/{sha}"
        data, _ = self._download(
            url, self._token(installation_id), self.max_tarball_bytes, keep="error"
        )
        return data

    # -- internals ----------------------------------------------------------------------------

    def _token(self, installation_id: int) -> str:
        return self.auth.installation_token(installation_id)

    def _request(self, url: str, token: str | None) -> httpx.Response:
        if not host_allowed(url):
            raise GitHubError(f"host not allowed: {urlsplit(url).hostname}")
        return self.http.get(url, headers=_headers(token), follow_redirects=False, timeout=60)

    def _get_json(self, path: str, token: str) -> dict[str, Any]:
        response = self._request(f"{API}{path}", token)
        _raise_for_status(response, f"GET {path}")
        body = response.json()
        if not isinstance(body, dict):
            raise GitHubError(f"unexpected response for GET {path}")
        return body

    def _download(self, url: str, token: str, cap: int, *, keep: str) -> tuple[bytes, bool]:
        """GET with one hand-followed redirect. Returns (bytes, truncated)."""
        response = self._request(url, token)
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("Location", "")
            if not host_allowed(location):
                raise GitHubError(
                    f"redirect to a host that is not allowed: {urlsplit(location).hostname}"
                )
            url, token_for_next = location, None  # never send the token to storage hosts
        else:
            _raise_for_status(response, "downloading")
            return self._cap(response.content, cap, keep)

        with self.http.stream(
            "GET", url, headers=_headers(token_for_next), follow_redirects=False, timeout=120
        ) as stream:
            _raise_for_status(stream, "downloading")
            buffer = bytearray()
            truncated = False
            for chunk in stream.iter_bytes():
                buffer.extend(chunk)
                if len(buffer) > cap:
                    if keep == "error":
                        raise GitHubError(f"download too large (limit {cap} bytes)")
                    del buffer[: len(buffer) - cap]
                    truncated = True
            return bytes(buffer), truncated

    @staticmethod
    def _cap(data: bytes, cap: int, keep: str) -> tuple[bytes, bool]:
        if len(data) <= cap:
            return data, False
        if keep == "error":
            raise GitHubError(f"download too large (limit {cap} bytes)")
        return data[-cap:], True
