"""GitHub client calls added in Phase 4: repo listing, OAuth check, Git Data and pull requests."""

import json
from collections.abc import Iterator

import httpx
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from apps.github_integration.client import (
    GitHubAppAuth,
    GitHubClient,
    GitHubError,
    RefExists,
)

API = "https://api.github.com"
REPO = "acme/shop"
TOKEN = "ghs_installationtoken123456789"


@pytest.fixture(scope="module")
def pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


@pytest.fixture
def mock() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        router.post(f"{API}/app/installations/77/access_tokens").respond(
            201, json={"token": TOKEN, "expires_at": "2099-01-01T00:00:00Z"}
        )
        yield router


@pytest.fixture
def client(pem: str) -> GitHubClient:
    http = httpx.Client()
    return GitHubClient(
        GitHubAppAuth(app_id="12345", private_key=pem, http=http),
        http=http,
        oauth_client_id="Iv1.client",
        oauth_client_secret="oauth-secret-value",
    )


def _repo(i: int) -> dict[str, object]:
    return {"id": i, "name": f"r{i}", "full_name": f"acme/r{i}", "default_branch": "main"}


# -- installations and repositories --------------------------------------------------------------


def test_get_installation_uses_the_app_jwt(client: GitHubClient, mock: respx.MockRouter) -> None:
    route = mock.get(f"{API}/app/installations/77").respond(
        200, json={"id": 77, "account": {"login": "acme", "type": "Organization"}}
    )
    info = client.get_installation(77)
    assert (info.id, info.account_login, info.account_type) == (77, "acme", "Organization")
    assert route.calls.last.request.headers["Authorization"].startswith("Bearer ey")


def test_installation_repositories_are_paginated(
    client: GitHubClient, mock: respx.MockRouter
) -> None:
    page2 = f"{API}/installation/repositories?per_page=100&page=2"
    mock.get(page2).respond(200, json={"repositories": [_repo(3)]})
    mock.get(f"{API}/installation/repositories?per_page=100").respond(
        200,
        json={"repositories": [_repo(1), _repo(2)]},
        headers={"Link": f'<{page2}>; rel="next"'},
    )
    repos = client.list_installation_repositories(77)
    assert [r.full_name for r in repos] == ["acme/r1", "acme/r2", "acme/r3"]


# -- OAuth: proving the user can access an installation ------------------------------------------


def test_oauth_code_exchange_and_user_installations(
    client: GitHubClient, mock: respx.MockRouter
) -> None:
    exchange = mock.post("https://github.com/login/oauth/access_token").respond(
        200, json={"access_token": "ghu_usertoken123456789", "token_type": "bearer"}
    )
    mock.get(f"{API}/user/installations?per_page=100").respond(
        200, json={"installations": [{"id": 77}, {"id": 88}]}
    )
    user_token = client.exchange_oauth_code("the-code")
    assert client.user_installation_ids(user_token) == {77, 88}
    sent = dict(x.split("=") for x in exchange.calls.last.request.content.decode().split("&"))
    assert sent == {
        "client_id": "Iv1.client",
        "client_secret": "oauth-secret-value",
        "code": "the-code",
    }


def test_oauth_error_does_not_leak_the_code_or_secret(
    client: GitHubClient, mock: respx.MockRouter
) -> None:
    mock.post("https://github.com/login/oauth/access_token").respond(
        200, json={"error": "bad_verification_code", "error_description": "expired"}
    )
    with pytest.raises(GitHubError) as exc:
        client.exchange_oauth_code("the-code")
    assert "the-code" not in str(exc.value) and "oauth-secret-value" not in str(exc.value)
    assert "bad_verification_code" in str(exc.value)


def test_oauth_needs_client_credentials(pem: str) -> None:
    http = httpx.Client()
    bare = GitHubClient(GitHubAppAuth(app_id="1", private_key=pem, http=http), http=http)
    with pytest.raises(GitHubError, match="client"):
        bare.exchange_oauth_code("x")


# -- Git Data and pull requests ------------------------------------------------------------------


def test_commit_tree_ref_and_pull(client: GitHubClient, mock: respx.MockRouter) -> None:
    mock.get(f"{API}/repos/{REPO}/git/commits/abc1234").respond(
        200, json={"sha": "abc1234", "tree": {"sha": "tree0"}, "parents": [{"sha": "p0"}]}
    )
    tree = mock.post(f"{API}/repos/{REPO}/git/trees").respond(201, json={"sha": "tree1"})
    commit = mock.post(f"{API}/repos/{REPO}/git/commits").respond(201, json={"sha": "c1"})
    ref = mock.post(f"{API}/repos/{REPO}/git/refs").respond(201, json={"ref": "x"})
    pull = mock.post(f"{API}/repos/{REPO}/pulls").respond(
        201, json={"number": 5, "html_url": "https://github.com/acme/shop/pull/5"}
    )

    base = client.get_commit(77, REPO, "abc1234")
    assert (base.tree_sha, base.parents) == ("tree0", ["p0"])
    entries = [{"path": "a.py", "mode": "100644", "type": "blob", "content": "x = 1\n"}]
    assert client.create_tree(77, REPO, base_tree="tree0", entries=entries) == "tree1"
    assert client.create_commit(77, REPO, message="fix", tree="tree1", parents=["abc123"]) == "c1"
    client.create_ref(77, REPO, branch="buildfix/1-abc1234", sha="c1")
    pr = client.create_pull(77, REPO, title="t", head="buildfix/1-abc1234", base="main", body="b")
    assert (pr.number, pr.url) == (5, "https://github.com/acme/shop/pull/5")

    assert json.loads(tree.calls.last.request.content) == {"base_tree": "tree0", "tree": entries}
    assert json.loads(commit.calls.last.request.content) == {
        "message": "fix",
        "tree": "tree1",
        "parents": ["abc123"],
    }
    assert json.loads(ref.calls.last.request.content) == {
        "ref": "refs/heads/buildfix/1-abc1234",
        "sha": "c1",
    }
    body = json.loads(pull.calls.last.request.content)
    assert body["head"] == "buildfix/1-abc1234" and body["base"] == "main"
    assert body["maintainer_can_modify"] is True
    assert pull.calls.last.request.headers["Authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize("branch", ["main", "feature/x", "buildfix", "refs/heads/buildfix/1"])
def test_refs_outside_our_namespace_are_refused(client: GitHubClient, branch: str) -> None:
    with pytest.raises(ValueError, match="buildfix/"):
        client.create_ref(77, REPO, branch=branch, sha="c1")


def test_existing_ref_raises_ref_exists(client: GitHubClient, mock: respx.MockRouter) -> None:
    mock.post(f"{API}/repos/{REPO}/git/refs").respond(
        422, json={"message": "Reference already exists"}
    )
    with pytest.raises(RefExists):
        client.create_ref(77, REPO, branch="buildfix/1-abc1234", sha="c1")


def test_get_ref_sha_and_find_open_pull(client: GitHubClient, mock: respx.MockRouter) -> None:
    mock.get(f"{API}/repos/{REPO}/git/ref/heads/buildfix/1-abc1234").respond(
        200, json={"object": {"sha": "c1"}}
    )
    mock.get(f"{API}/repos/{REPO}/git/ref/heads/buildfix/2-abc1234").respond(404, json={})
    mock.get(
        f"{API}/repos/{REPO}/pulls?head=acme:buildfix/1-abc1234&state=open&per_page=5"
    ).respond(200, json=[{"number": 5, "html_url": "https://github.com/acme/shop/pull/5"}])
    assert client.get_ref_sha(77, REPO, "buildfix/1-abc1234") == "c1"
    assert client.get_ref_sha(77, REPO, "buildfix/2-abc1234") is None
    found = client.find_open_pull(77, REPO, "buildfix/1-abc1234")
    assert found is not None and found.number == 5


def test_writes_go_only_to_allowed_hosts(client: GitHubClient) -> None:
    with pytest.raises(GitHubError, match="host not allowed"):
        client._post_json("https://evil.example/x", TOKEN, {})
