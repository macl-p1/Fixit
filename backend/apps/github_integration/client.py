"""GitHub App client (SPEC §3.2, §9).

- Authenticates as the App with a short-lived RS256 JWT, then as an installation with a
  1-hour token cached in memory. Tokens are never stored, logged or put in exceptions.
- Talks only to allowlisted HTTPS hosts. Redirects (logs, tarballs) are followed by hand,
  checked against the allowlist, and requested *without* the Authorization header.
- Downloads are size-capped.
"""

import json
import re
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
import jwt

API = "https://api.github.com"
API_VERSION = "2022-11-28"
USER_AGENT = "buildfix-ai"

_EXACT_HOSTS = {"api.github.com", "codeload.github.com", "github.com"}
OAUTH_TOKEN_URL = "https://github.com/login/oauth/access_token"  # noqa: S105 - a URL
BOT_BRANCH_PREFIX = "buildfix/"
_HOST_SUFFIXES = (
    ".actions.githubusercontent.com",
    ".githubusercontent.com",
    ".blob.core.windows.net",
)
_REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_LINK_NEXT = re.compile(r'<([^>]+)>;\s*rel="next"')

# Least-privilege token scopes (M1): every call gets a token for one repository with only the
# permissions it needs. Reading logs, runs and code never holds write access.
READ = {"actions": "read", "contents": "read", "metadata": "read"}
WRITE = {"contents": "write", "pull_requests": "write", "metadata": "read"}
# GitHub refuses App writes to files under .github/workflows/ without this; it is requested
# only for a pull request whose patch changes a workflow file.
WRITE_WORKFLOWS = {**WRITE, "workflows": "write"}
LIST = {"metadata": "read"}

DEFAULT_MAX_LOG_BYTES = 5 * 1024 * 1024
DEFAULT_MAX_TARBALL_BYTES = 100 * 1024 * 1024


class GitHubError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class GitHubNotFound(GitHubError):
    """404/410: missing, inaccessible, or (for logs) expired."""


class RefExists(GitHubError):
    """422 when creating a branch that already exists."""


@dataclass(frozen=True)
class InstallationInfo:
    id: int
    account_login: str
    account_type: str
    account_id: int | None = None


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
    # Every actor GitHub reports (actor and triggering_actor), for the bot check (audit_2 H2).
    actor_logins: tuple[str, ...] = ()


@dataclass(frozen=True)
class CommitInfo:
    sha: str
    tree_sha: str
    parents: list[str]


@dataclass(frozen=True)
class PullInfo:
    number: int
    url: str


@dataclass(frozen=True)
class Job:
    id: int
    name: str
    conclusion: str | None


def _installation_info(body: dict[str, Any]) -> InstallationInfo:
    account = body.get("account") or {}
    raw_id = account.get("id")
    return InstallationInfo(
        int(body["id"]),
        str(account.get("login", "")),
        str(account.get("type", "")),
        raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else None,
    )


def _write_scope(workflows: bool) -> dict[str, str]:
    return WRITE_WORKFLOWS if workflows else WRITE


def host_allowed(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and (host in _EXACT_HOSTS or host.endswith(_HOST_SUFFIXES))


def _check_sha(sha: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{7,40}", sha):
        raise ValueError(f"invalid commit SHA: {sha!r}")
    return sha


def _check_bot_branch(branch: str) -> str:
    """BuildFix only ever creates or opens PRs from its own ``buildfix/...`` branches."""
    if not re.fullmatch(r"buildfix/[A-Za-z0-9._-]+", branch):
        raise ValueError(f"refusing branch outside buildfix/: {branch!r}")
    return branch


def _check_repo(full_name: str) -> str:
    if not _REPO_NAME.match(full_name) or ".." in full_name:
        raise ValueError(f"invalid repository name: {full_name!r}")
    return full_name


class GitHubAppAuth:
    def __init__(self, app_id: str, private_key: str, http: httpx.Client) -> None:
        self.app_id = app_id
        self._private_key = private_key
        self._http = http
        self._tokens: dict[
            tuple[int, tuple[str, tuple[tuple[str, str], ...]]], tuple[str, float]
        ] = {}
        self._lock = threading.Lock()

    def app_jwt(self) -> str:
        now = int(time.time())
        claims = {"iat": now - 60, "exp": now + 540, "iss": self.app_id}
        return jwt.encode(claims, self._private_key, algorithm="RS256")

    def installation_token(
        self,
        installation_id: int,
        *,
        repository: str | None = None,
        permissions: dict[str, str] | None = None,
    ) -> str:
        """A token for one installation, narrowed (least privilege) to one repository and to
        the given permissions when they are passed. Cached per scope until 10 minutes before
        it expires."""
        scope = (repository or "", tuple(sorted((permissions or {}).items())))
        key = (int(installation_id), scope)
        with self._lock:
            cached = self._tokens.get(key)
            if cached and cached[1] - time.time() > 600:
                return cached[0]
            payload: dict[str, Any] = {}
            if repository:
                payload["repositories"] = [repository]
            if permissions:
                payload["permissions"] = dict(permissions)
            response = self._http.post(
                f"{API}/app/installations/{int(installation_id)}/access_tokens",
                headers=_headers(self.app_jwt()),
                json=payload or None,
                timeout=30,
            )
            _raise_for_status(response, "creating installation token")
            body = response.json()
            expires = datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00")).timestamp()
            self._tokens[key] = (body["token"], expires)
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


def _raise_for_status_streamed(response: httpx.Response, action: str) -> None:
    """``_raise_for_status`` for a streamed response: reads at most a small error body."""
    if response.is_success:
        return
    body = b""
    for chunk in response.iter_bytes():
        body += chunk
        if len(body) > 64 * 1024:
            break
    try:
        message = str(json.loads(body or b"{}").get("message", ""))[:200]
    except (ValueError, AttributeError):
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
        oauth_client_id: str = "",
        oauth_client_secret: str = "",
    ) -> None:
        self.auth = auth
        self.http = http or httpx.Client(timeout=60)
        self.max_log_bytes = max_log_bytes
        self.max_tarball_bytes = max_tarball_bytes
        self._oauth_client_id = oauth_client_id
        self._oauth_client_secret = oauth_client_secret

    # -- metadata -----------------------------------------------------------------------------

    def get_repo_installation(self, full_name: str) -> InstallationInfo:
        body = self._get_json(f"/repos/{_check_repo(full_name)}/installation", self.auth.app_jwt())
        return _installation_info(body)

    def get_repository(self, installation_id: int, full_name: str) -> RepositoryInfo:
        body = self._get_json(
            f"/repos/{_check_repo(full_name)}", self._repo_token(installation_id, full_name, READ)
        )
        return RepositoryInfo(
            int(body["id"]), str(body["name"]), str(body["full_name"]), str(body["default_branch"])
        )

    def get_workflow_run(self, installation_id: int, full_name: str, run_id: int) -> WorkflowRun:
        body = self._get_json(
            f"/repos/{_check_repo(full_name)}/actions/runs/{int(run_id)}",
            self._repo_token(installation_id, full_name, READ),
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
            # audit_2 H2: fail closed. GitHub reports no head repository once a fork is deleted,
            # and the webhook path already treats that as a fork.
            is_from_fork=head_repo_id is None or head_repo_id != repo_id,
            actor_logins=tuple(
                str(a.get("login", ""))
                for a in (body.get("actor"), body.get("triggering_actor"))
                if isinstance(a, dict) and a.get("login")
            ),
        )

    def list_recent_failed_runs(
        self, installation_id: int, full_name: str, since: datetime
    ) -> list[int]:
        """IDs of completed runs since ``since`` that failed or timed out (item 5: polling for
        failures whose webhook was missed). At most one page of 50, newest first."""
        stamp = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        body = self._get_json(
            f"/repos/{_check_repo(full_name)}/actions/runs"
            f"?status=completed&created=%3E%3D{stamp}&per_page=50",
            self._repo_token(installation_id, full_name, READ),
        )
        runs = body.get("workflow_runs") or []
        return [
            int(r["id"])
            for r in runs
            if isinstance(r, dict)
            and isinstance(r.get("id"), int)
            and r.get("conclusion") in ("failure", "timed_out")
        ]

    def list_failed_jobs(self, installation_id: int, full_name: str, run_id: int) -> list[Job]:
        token = self._repo_token(installation_id, full_name, READ)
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

    def get_installation(self, installation_id: int) -> InstallationInfo:
        body = self._get_json(f"/app/installations/{int(installation_id)}", self.auth.app_jwt())
        return _installation_info(body)

    def list_installation_repositories(self, installation_id: int) -> list[RepositoryInfo]:
        items = self._paginate(
            f"{API}/installation/repositories?per_page=100",
            self.auth.installation_token(installation_id, permissions=LIST),
            "repositories",
        )
        return [
            RepositoryInfo(
                int(r["id"]), str(r["name"]), str(r["full_name"]), str(r["default_branch"])
            )
            for r in items
        ]

    # -- OAuth (install callback: does this user really have access?) --------------------------

    def exchange_oauth_code(self, code: str) -> str:
        """Trade the install callback's ``code`` for a user token. Used once, never stored."""
        if not (self._oauth_client_id and self._oauth_client_secret):
            raise GitHubError("GitHub App OAuth client ID/secret are not configured")
        if not host_allowed(OAUTH_TOKEN_URL):
            raise GitHubError("host not allowed: github.com")
        response = self.http.post(
            OAUTH_TOKEN_URL,
            data={
                "client_id": self._oauth_client_id,
                "client_secret": self._oauth_client_secret,
                "code": code,
            },
            headers={"Accept": "application/json", "User-Agent": USER_AGENT},
            follow_redirects=False,
            timeout=30,
        )
        _raise_for_status(response, "exchanging the OAuth code")
        body = response.json()
        token = body.get("access_token") if isinstance(body, dict) else None
        if not token:
            error = str(body.get("error", "unknown")) if isinstance(body, dict) else "unknown"
            raise GitHubError(f"GitHub OAuth code exchange failed: {error[:80]}")
        return str(token)

    def user_installation_ids(self, user_token: str) -> set[int]:
        items = self._paginate(
            f"{API}/user/installations?per_page=100", user_token, "installations"
        )
        return {int(i["id"]) for i in items}

    # -- Git Data and pull requests (write; Phase 4) -------------------------------------------

    def get_commit(self, installation_id: int, full_name: str, sha: str) -> CommitInfo:
        body = self._get_json(
            f"/repos/{_check_repo(full_name)}/git/commits/{_check_sha(sha)}",
            self._repo_token(installation_id, full_name, READ),
        )
        return CommitInfo(
            str(body["sha"]),
            str(body["tree"]["sha"]),
            [str(p["sha"]) for p in body.get("parents", [])],
        )

    def create_tree(
        self,
        installation_id: int,
        full_name: str,
        *,
        base_tree: str,
        entries: list[dict[str, Any]],
        workflows: bool = False,
    ) -> str:
        body = self._post_json(
            f"{API}/repos/{_check_repo(full_name)}/git/trees",
            self._repo_token(installation_id, full_name, _write_scope(workflows)),
            {"base_tree": base_tree, "tree": entries},
        )
        return str(body["sha"])

    def create_commit(
        self,
        installation_id: int,
        full_name: str,
        *,
        message: str,
        tree: str,
        parents: list[str],
        workflows: bool = False,
    ) -> str:
        body = self._post_json(
            f"{API}/repos/{_check_repo(full_name)}/git/commits",
            self._repo_token(installation_id, full_name, _write_scope(workflows)),
            {"message": message, "tree": tree, "parents": parents},
        )
        return str(body["sha"])

    def create_ref(
        self,
        installation_id: int,
        full_name: str,
        *,
        branch: str,
        sha: str,
        workflows: bool = False,
    ) -> None:
        """Create ``refs/heads/<branch>``. Only BuildFix's own ``buildfix/`` branches."""
        _check_bot_branch(branch)
        try:
            self._post_json(
                f"{API}/repos/{_check_repo(full_name)}/git/refs",
                self._repo_token(installation_id, full_name, _write_scope(workflows)),
                {"ref": f"refs/heads/{branch}", "sha": sha},
            )
        except GitHubError as exc:
            if exc.status == 422 and "already exists" in str(exc):
                raise RefExists(str(exc), 422) from exc
            raise

    def get_ref_sha(self, installation_id: int, full_name: str, branch: str) -> str | None:
        _check_bot_branch(branch)
        try:
            body = self._get_json(
                f"/repos/{_check_repo(full_name)}/git/ref/heads/{branch}",
                self._repo_token(installation_id, full_name, WRITE),
            )
        except GitHubNotFound:
            return None
        return str(body["object"]["sha"])

    def create_pull(
        self,
        installation_id: int,
        full_name: str,
        *,
        title: str,
        head: str,
        base: str,
        body: str,
        workflows: bool = False,
    ) -> PullInfo:
        _check_bot_branch(head)
        data = self._post_json(
            f"{API}/repos/{_check_repo(full_name)}/pulls",
            self._repo_token(installation_id, full_name, _write_scope(workflows)),
            {
                "title": title,
                "head": head,
                "base": base,
                "body": body,
                "maintainer_can_modify": True,
            },
        )
        return PullInfo(int(data["number"]), str(data["html_url"]))

    def find_open_pull(self, installation_id: int, full_name: str, branch: str) -> PullInfo | None:
        _check_bot_branch(branch)
        owner = _check_repo(full_name).split("/")[0]
        response = self._request(
            f"{API}/repos/{full_name}/pulls?head={owner}:{branch}&state=open&per_page=5",
            self._repo_token(installation_id, full_name, WRITE),
        )
        _raise_for_status(response, "listing pull requests")
        pulls = response.json()
        if not isinstance(pulls, list) or not pulls:
            return None
        return PullInfo(int(pulls[0]["number"]), str(pulls[0]["html_url"]))

    # -- downloads ----------------------------------------------------------------------------

    def download_job_log(self, installation_id: int, full_name: str, job_id: int) -> str:
        url = f"{API}/repos/{_check_repo(full_name)}/actions/jobs/{int(job_id)}/logs"
        data, truncated = self._download(
            url, self._repo_token(installation_id, full_name, READ), self.max_log_bytes, keep="tail"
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
            url,
            self._repo_token(installation_id, full_name, READ),
            self.max_tarball_bytes,
            keep="error",
        )
        return data

    # -- internals ----------------------------------------------------------------------------

    def _repo_token(self, installation_id: int, full_name: str, permissions: dict[str, str]) -> str:
        name = _check_repo(full_name).split("/", 1)[1]
        return self.auth.installation_token(
            installation_id, repository=name, permissions=permissions
        )

    def _request(self, url: str, token: str | None) -> httpx.Response:
        if not host_allowed(url):
            raise GitHubError(f"host not allowed: {urlsplit(url).hostname}")
        return self.http.get(url, headers=_headers(token), follow_redirects=False, timeout=60)

    def _paginate(
        self, url: str, token: str, key: str, max_pages: int = 10
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        next_url: str | None = url
        pages = 0
        while next_url and pages < max_pages:
            response = self._request(next_url, token)
            _raise_for_status(response, "listing")
            items.extend(response.json().get(key, []))
            match = _LINK_NEXT.search(response.headers.get("Link", ""))
            next_url = match.group(1) if match else None
            pages += 1
        return items

    def _post_json(self, url: str, token: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not host_allowed(url):
            raise GitHubError(f"host not allowed: {urlsplit(url).hostname}")
        response = self.http.post(
            url, json=payload, headers=_headers(token), follow_redirects=False, timeout=60
        )
        _raise_for_status(response, f"POST {urlsplit(url).path}")
        body = response.json()
        if not isinstance(body, dict):
            raise GitHubError(f"unexpected response for POST {urlsplit(url).path}")
        return body

    def _get_json(self, path: str, token: str) -> dict[str, Any]:
        response = self._request(f"{API}{path}", token)
        _raise_for_status(response, f"GET {path}")
        body = response.json()
        if not isinstance(body, dict):
            raise GitHubError(f"unexpected response for GET {path}")
        return body

    def _download(self, url: str, token: str, cap: int, *, keep: str) -> tuple[bytes, bool]:
        """GET with one hand-followed redirect, streamed and capped while reading (audit_1 L4).
        Returns (bytes, truncated)."""
        if not host_allowed(url):
            raise GitHubError(f"host not allowed: {urlsplit(url).hostname}")
        with self.http.stream(
            "GET", url, headers=_headers(token), follow_redirects=False, timeout=120
        ) as first:
            if first.status_code not in (301, 302, 303, 307, 308):
                _raise_for_status_streamed(first, "downloading")
                return self._read_capped(first, cap, keep)
            location = first.headers.get("Location", "")
        if not host_allowed(location):
            raise GitHubError(
                f"redirect to a host that is not allowed: {urlsplit(location).hostname}"
            )
        # never send the token to storage hosts
        with self.http.stream(
            "GET", location, headers=_headers(None), follow_redirects=False, timeout=120
        ) as stream:
            _raise_for_status_streamed(stream, "downloading")
            return self._read_capped(stream, cap, keep)

    @staticmethod
    def _read_capped(stream: httpx.Response, cap: int, keep: str) -> tuple[bytes, bool]:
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
