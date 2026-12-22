"""GitHub App client (PLAN Phase 2): auth, metadata, logs, tarballs, host allowlist."""

import gzip
import json
from collections.abc import Iterator

import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from apps.github_integration.client import (
    GitHubAppAuth,
    GitHubClient,
    GitHubError,
    GitHubNotFound,
)

API = "https://api.github.com"
REPO = "acme/shop"


@pytest.fixture(scope="module")
def keypair() -> tuple[str, rsa.RSAPublicKey]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return pem, key.public_key()


@pytest.fixture
def mock() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        router.post(f"{API}/app/installations/77/access_tokens").respond(
            201,
            json={"token": "ghs_installationtoken123456789", "expires_at": "2099-01-01T00:00:00Z"},
        )
        yield router


@pytest.fixture
def client(keypair: tuple[str, rsa.RSAPublicKey]) -> GitHubClient:
    http = httpx.Client()
    return GitHubClient(GitHubAppAuth(app_id="12345", private_key=keypair[0], http=http), http=http)


def test_app_jwt_is_signed_rs256_with_app_id(keypair: tuple[str, rsa.RSAPublicKey]) -> None:
    auth = GitHubAppAuth(app_id="12345", private_key=keypair[0], http=httpx.Client())
    claims = jwt.decode(auth.app_jwt(), keypair[1], algorithms=["RS256"])
    assert claims["iss"] == "12345"
    assert claims["exp"] - claims["iat"] <= 600


def test_installation_token_is_cached(client: GitHubClient, mock: respx.MockRouter) -> None:
    run = mock.get(f"{API}/repos/{REPO}/actions/runs/9").respond(200, json=_run())
    client.get_workflow_run(77, REPO, 9)
    client.get_workflow_run(77, REPO, 9)
    assert mock.routes[0].call_count == 1  # one token for both calls
    assert (
        run.calls.last.request.headers["Authorization"] == "Bearer ghs_installationtoken123456789"
    )


def test_get_repo_installation_uses_the_app_jwt(
    client: GitHubClient, mock: respx.MockRouter
) -> None:
    route = mock.get(f"{API}/repos/{REPO}/installation").respond(
        200, json={"id": 77, "account": {"login": "acme", "type": "Organization"}}
    )
    info = client.get_repo_installation(REPO)
    assert (info.id, info.account_login, info.account_type) == (77, "acme", "Organization")
    assert route.calls.last.request.headers["Authorization"].startswith("Bearer ey")


def _run(**overrides: object) -> dict[str, object]:
    run: dict[str, object] = {
        "id": 9,
        "name": "CI",
        "head_branch": "main",
        "head_sha": "a" * 40,
        "run_attempt": 2,
        "status": "completed",
        "conclusion": "failure",
        "event": "push",
        "repository": {"id": 1},
        "head_repository": {"id": 1},
        "triggering_actor": {"login": "dev"},
    }
    run.update(overrides)
    return run


def test_get_workflow_run(client: GitHubClient, mock: respx.MockRouter) -> None:
    mock.get(f"{API}/repos/{REPO}/actions/runs/9").respond(
        200, json=_run(head_repository={"id": 2})
    )
    run = client.get_workflow_run(77, REPO, 9)
    assert (run.name, run.head_branch, run.head_sha, run.run_attempt) == ("CI", "main", "a" * 40, 2)
    assert run.conclusion == "failure"
    assert run.is_from_fork is True
    assert run.actor_login == "dev"


def test_get_repository(client: GitHubClient, mock: respx.MockRouter) -> None:
    mock.get(f"{API}/repos/{REPO}").respond(
        200, json={"id": 1, "name": "shop", "full_name": REPO, "default_branch": "trunk"}
    )
    repo = client.get_repository(77, REPO)
    assert (repo.id, repo.name, repo.default_branch) == (1, "shop", "trunk")


def test_list_failed_jobs_paginates(client: GitHubClient, mock: respx.MockRouter) -> None:
    page2 = f"{API}/repos/{REPO}/actions/runs/9/jobs?filter=latest&per_page=100&page=2"
    mock.get(f"{API}/repos/{REPO}/actions/runs/9/jobs", params={"page": "2"}).respond(
        200, json={"jobs": [{"id": 3, "name": "lint", "conclusion": "failure"}]}
    )
    mock.get(f"{API}/repos/{REPO}/actions/runs/9/jobs").respond(
        200,
        json={
            "jobs": [
                {"id": 1, "name": "build", "conclusion": "success"},
                {"id": 2, "name": "test", "conclusion": "failure"},
            ]
        },
        headers={"Link": f'<{page2}>; rel="next"'},
    )
    jobs = client.list_failed_jobs(77, REPO, 9)
    assert [(j.id, j.name) for j in jobs] == [(2, "test"), (3, "lint")]


def test_job_log_follows_redirect_without_leaking_the_token(
    client: GitHubClient, mock: respx.MockRouter
) -> None:
    blob = "https://productionresultssa1.blob.core.windows.net/logs/job.txt?sig=abc"
    mock.get(f"{API}/repos/{REPO}/actions/jobs/2/logs").respond(302, headers={"Location": blob})
    download = mock.get(blob).respond(200, text="line 1\nE   boom\n")
    assert client.download_job_log(77, REPO, 2) == "line 1\nE   boom\n"
    assert "Authorization" not in download.calls.last.request.headers


def test_redirect_to_unknown_host_is_refused(client: GitHubClient, mock: respx.MockRouter) -> None:
    mock.get(f"{API}/repos/{REPO}/actions/jobs/2/logs").respond(
        302, headers={"Location": "https://evil.example.com/steal"}
    )
    evil = mock.get("https://evil.example.com/steal").respond(200, text="x")
    with pytest.raises(GitHubError, match="not allowed"):
        client.download_job_log(77, REPO, 2)
    assert not evil.called


def test_plain_http_redirect_is_refused(client: GitHubClient, mock: respx.MockRouter) -> None:
    mock.get(f"{API}/repos/{REPO}/actions/jobs/2/logs").respond(
        302, headers={"Location": "http://productionresultssa1.blob.core.windows.net/x"}
    )
    with pytest.raises(GitHubError, match="not allowed"):
        client.download_job_log(77, REPO, 2)


def test_job_log_over_the_cap_keeps_the_tail(
    keypair: tuple[str, rsa.RSAPublicKey], mock: respx.MockRouter
) -> None:
    http = httpx.Client()
    small = GitHubClient(GitHubAppAuth("12345", keypair[0], http), http=http, max_log_bytes=50)
    blob = "https://pipelines.actions.githubusercontent.com/log"
    mock.get(f"{API}/repos/{REPO}/actions/jobs/2/logs").respond(302, headers={"Location": blob})
    mock.get(blob).respond(200, text="noise\n" * 100 + "E   the real error\n")
    log = small.download_job_log(77, REPO, 2)
    assert len(log.encode()) <= 50 + 40
    assert log.endswith("E   the real error\n")
    assert "truncated" in log


def test_expired_logs_raise_not_found(client: GitHubClient, mock: respx.MockRouter) -> None:
    mock.get(f"{API}/repos/{REPO}/actions/jobs/2/logs").respond(410, json={"message": "Gone"})
    with pytest.raises(GitHubNotFound):
        client.download_job_log(77, REPO, 2)


def test_tarball_download_and_cap(
    keypair: tuple[str, rsa.RSAPublicKey], client: GitHubClient, mock: respx.MockRouter
) -> None:
    sha = "b" * 40
    code = f"https://codeload.github.com/{REPO}/legacy.tar.gz/{sha}"
    mock.get(f"{API}/repos/{REPO}/tarball/{sha}").respond(302, headers={"Location": code})
    payload = gzip.compress(b"tar bytes")
    mock.get(code).respond(200, content=payload)
    assert client.download_tarball(77, REPO, sha) == payload

    http = httpx.Client()
    tiny = GitHubClient(GitHubAppAuth("12345", keypair[0], http), http=http, max_tarball_bytes=5)
    with pytest.raises(GitHubError, match="too large"):
        tiny.download_tarball(77, REPO, sha)


def test_errors_do_not_include_the_token(client: GitHubClient, mock: respx.MockRouter) -> None:
    mock.get(f"{API}/repos/{REPO}/actions/runs/9").respond(500, json={"message": "boom"})
    with pytest.raises(GitHubError) as excinfo:
        client.get_workflow_run(77, REPO, 9)
    assert "ghs_" not in str(excinfo.value)
    assert excinfo.value.status == 500


def test_rejects_malformed_repo_names(client: GitHubClient) -> None:
    for bad in ("acme", "acme/shop/extra", "../x/y", "acme/sh op"):
        with pytest.raises(ValueError):
            client.get_repo_installation(bad)


def test_json_shapes_are_parsed_defensively(client: GitHubClient, mock: respx.MockRouter) -> None:
    mock.get(f"{API}/repos/{REPO}/actions/runs/9").respond(
        200, content=json.dumps(_run(head_repository=None))
    )
    # audit_2 H2: no head repository (a deleted fork) counts as a fork, as in the webhook path.
    assert client.get_workflow_run(77, REPO, 9).is_from_fork is True


def test_both_actors_are_reported(client: GitHubClient, mock: respx.MockRouter) -> None:
    mock.get(f"{API}/repos/{REPO}/actions/runs/9").respond(
        200, json=_run(actor={"login": "buildfix-test[bot]"}, triggering_actor={"login": "dev"})
    )
    run = client.get_workflow_run(77, REPO, 9)
    assert set(run.actor_logins) == {"buildfix-test[bot]", "dev"}


# -- least-privilege installation tokens (security hardening M1) -------------------------------


def _token_requests(mock: respx.MockRouter) -> list[dict[str, object]]:
    route = mock.routes[0]
    return [json.loads(call.request.content or b"{}") for call in route.calls]


def test_read_calls_get_a_read_only_token_for_one_repository(
    client: GitHubClient, mock: respx.MockRouter
) -> None:
    mock.get(f"{API}/repos/{REPO}/actions/runs/9").respond(200, json=_run())
    client.get_workflow_run(77, REPO, 9)
    assert _token_requests(mock) == [
        {
            "repositories": ["shop"],
            "permissions": {"actions": "read", "contents": "read", "metadata": "read"},
        }
    ]


def test_write_calls_get_a_separate_write_token_for_one_repository(
    client: GitHubClient, mock: respx.MockRouter
) -> None:
    mock.get(f"{API}/repos/{REPO}/actions/runs/9").respond(200, json=_run())
    mock.post(f"{API}/repos/{REPO}/git/refs").respond(201, json={"ref": "refs/heads/buildfix/1-a"})
    client.get_workflow_run(77, REPO, 9)
    client.create_ref(77, REPO, branch="buildfix/1-abc", sha="a" * 40)
    client.create_ref(77, REPO, branch="buildfix/1-abd", sha="a" * 40)
    bodies = _token_requests(mock)
    assert len(bodies) == 2  # one per scope, each cached
    assert bodies[1] == {
        "repositories": ["shop"],
        "permissions": {"contents": "write", "metadata": "read", "pull_requests": "write"},
    }
    assert "actions" not in bodies[1]["permissions"]  # type: ignore[operator]


def test_listing_repositories_gets_a_metadata_only_token(
    client: GitHubClient, mock: respx.MockRouter
) -> None:
    mock.get(f"{API}/installation/repositories?per_page=100").respond(
        200, json={"repositories": []}
    )
    client.list_installation_repositories(77)
    assert _token_requests(mock) == [{"permissions": {"metadata": "read"}}]


def test_token_scopes_never_include_other_repositories(
    client: GitHubClient, mock: respx.MockRouter
) -> None:
    mock.get(f"{API}/repos/acme/other/actions/runs/9").respond(200, json=_run())
    mock.get(f"{API}/repos/{REPO}/actions/runs/9").respond(200, json=_run())
    client.get_workflow_run(77, REPO, 9)
    client.get_workflow_run(77, "acme/other", 9)
    assert [b["repositories"] for b in _token_requests(mock)] == [["shop"], ["other"]]


def test_workflow_file_writes_also_get_the_workflows_permission(
    client: GitHubClient, mock: respx.MockRouter
) -> None:
    """GitHub refuses App writes under .github/workflows/ without `workflows: write`; that
    scope is requested only for those writes, never for ordinary ones."""
    mock.post(f"{API}/repos/{REPO}/git/refs").respond(201, json={"ref": "refs/heads/buildfix/1-a"})
    client.create_ref(77, REPO, branch="buildfix/1-abc", sha="a" * 40)
    client.create_ref(77, REPO, branch="buildfix/1-abd", sha="a" * 40, workflows=True)
    bodies = _token_requests(mock)
    assert bodies[0]["permissions"] == {
        "contents": "write",
        "metadata": "read",
        "pull_requests": "write",
    }
    assert bodies[1] == {
        "repositories": ["shop"],
        "permissions": {
            "contents": "write",
            "metadata": "read",
            "pull_requests": "write",
            "workflows": "write",
        },
    }


def test_direct_download_stops_reading_at_the_cap(
    keypair: tuple[str, rsa.RSAPublicKey], mock: respx.MockRouter
) -> None:
    """audit_1 L4: a response that isn't a redirect is streamed and capped while reading, never
    loaded whole first."""
    sha = "c" * 40
    served: list[int] = []

    def chunks() -> Iterator[bytes]:
        for i in range(1000):
            served.append(i)
            yield b"x" * 1024

    mock.get(f"{API}/repos/{REPO}/tarball/{sha}").mock(
        side_effect=lambda request: httpx.Response(200, content=chunks())
    )
    http = httpx.Client()
    tiny = GitHubClient(
        GitHubAppAuth("12345", keypair[0], http), http=http, max_tarball_bytes=10 * 1024
    )
    with pytest.raises(GitHubError, match="too large"):
        tiny.download_tarball(77, REPO, sha)
    assert len(served) < 50  # stopped soon after 10 KiB, not after the whole megabyte
