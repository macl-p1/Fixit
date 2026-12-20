"""Install flow, installations, and connecting/disconnecting repositories (PLAN Phase 4)."""

from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core import signing
from rest_framework.test import APIClient

from apps.github_integration.client import GitHubError, InstallationInfo, RepositoryInfo
from apps.github_integration.models import GitHubInstallation
from apps.organizations.models import Role
from apps.repositories.models import Repository
from tests.factories import (
    GitHubInstallationFactory,
    OrganizationFactory,
    OrganizationMemberFactory,
    RepositoryFactory,
)

pytestmark = pytest.mark.django_db


class FakeGitHub:
    def __init__(self) -> None:
        self.user_installations: set[int] = {4242}
        self.repos: dict[int, list[RepositoryInfo]] = {}
        self.codes: list[str] = []

    def exchange_oauth_code(self, code: str) -> str:
        if code == "bad":
            raise GitHubError("GitHub OAuth code exchange failed: bad_verification_code")
        self.codes.append(code)
        return "ghu_user"

    def user_installation_ids(self, user_token: str) -> set[int]:
        assert user_token == "ghu_user"
        return self.user_installations

    def get_installation(self, installation_id: int) -> InstallationInfo:
        return InstallationInfo(installation_id, "acme", "Organization")

    def list_installation_repositories(self, installation_id: int) -> list[RepositoryInfo]:
        return self.repos.get(installation_id, [])


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    gh = FakeGitHub()
    monkeypatch.setattr("apps.github_integration.services.github", lambda: gh)
    return gh


def _client_for(user: Any) -> APIClient:
    api = APIClient()
    api.force_login(user)  # session-backed: the install state lives in the session
    return api


@pytest.fixture
def owner() -> Any:
    return OrganizationFactory().owner


def _org(user: Any) -> Any:
    return user.memberships.get().organization


def _start_install(api: APIClient, **params: Any) -> str:
    response = api.get("/api/github/install/", params)
    assert response.status_code == 302, response.content
    url = urlsplit(response["Location"])
    assert (url.scheme, url.netloc, url.path) == (
        "https",
        "github.com",
        "/apps/buildfix-test/installations/new",
    )
    return parse_qs(url.query)["state"][0]


# -- install ------------------------------------------------------------------------------------


def test_install_needs_login() -> None:
    assert APIClient().get("/api/github/install/").status_code in (401, 403)


def test_install_and_callback_link_the_installation(owner: Any, fake: FakeGitHub) -> None:
    api = _client_for(owner)
    state = _start_install(api)
    response = api.get(
        "/api/github/callback/",
        {"installation_id": 4242, "setup_action": "install", "code": "c1", "state": state},
    )
    assert response.status_code == 201, response.content
    inst = GitHubInstallation.objects.get(installation_id=4242)
    assert inst.organization == _org(owner)
    assert (inst.account_login, inst.account_type) == ("acme", "Organization")
    assert response.json()["installation_id"] == 4242


def test_developers_cannot_install(fake: FakeGitHub) -> None:
    member = OrganizationMemberFactory(role=Role.DEVELOPER)
    response = _client_for(member.user).get(
        "/api/github/install/", {"organization": member.organization_id}
    )
    assert response.status_code == 403


def test_install_for_someone_elses_org_is_refused(owner: Any, fake: FakeGitHub) -> None:
    other = OrganizationFactory()
    response = _client_for(owner).get("/api/github/install/", {"organization": other.pk})
    assert response.status_code == 403


def test_state_from_another_user_is_rejected(owner: Any, fake: FakeGitHub) -> None:
    state = _start_install(_client_for(owner))
    intruder = OrganizationFactory().owner
    api = _client_for(intruder)
    _start_install(api)  # the intruder has a session nonce of their own
    response = api.get(
        "/api/github/callback/", {"installation_id": 4242, "code": "c1", "state": state}
    )
    assert response.status_code == 400
    assert not GitHubInstallation.objects.exists()


@pytest.mark.parametrize("state", ["", "garbage", signing.dumps({"u": 1, "o": 1, "n": "x"})])
def test_forged_state_is_rejected(owner: Any, fake: FakeGitHub, state: str) -> None:
    api = _client_for(owner)
    _start_install(api)
    response = api.get(
        "/api/github/callback/", {"installation_id": 4242, "code": "c1", "state": state}
    )
    assert response.status_code == 400
    assert not fake.codes  # rejected before talking to GitHub


def test_expired_state_is_rejected(owner: Any, fake: FakeGitHub, settings: Any) -> None:
    api = _client_for(owner)
    state = _start_install(api)
    settings.GITHUB_INSTALL_STATE_MAX_AGE = -1
    response = api.get(
        "/api/github/callback/", {"installation_id": 4242, "code": "c1", "state": state}
    )
    assert response.status_code == 400


def test_state_is_single_use(owner: Any, fake: FakeGitHub) -> None:
    api = _client_for(owner)
    state = _start_install(api)
    params = {"installation_id": 4242, "code": "c1", "state": state}
    assert api.get("/api/github/callback/", params).status_code == 201
    assert api.get("/api/github/callback/", params).status_code == 400


def test_installation_the_user_cannot_access_is_rejected(owner: Any, fake: FakeGitHub) -> None:
    fake.user_installations = {1}
    api = _client_for(owner)
    state = _start_install(api)
    response = api.get(
        "/api/github/callback/", {"installation_id": 4242, "code": "c1", "state": state}
    )
    assert response.status_code == 403
    assert not GitHubInstallation.objects.exists()


def test_bad_oauth_code_is_rejected(owner: Any, fake: FakeGitHub) -> None:
    api = _client_for(owner)
    state = _start_install(api)
    response = api.get(
        "/api/github/callback/", {"installation_id": 4242, "code": "bad", "state": state}
    )
    assert response.status_code == 400


def test_installation_owned_by_another_org_is_refused(owner: Any, fake: FakeGitHub) -> None:
    GitHubInstallationFactory(installation_id=4242)
    api = _client_for(owner)
    state = _start_install(api)
    response = api.get(
        "/api/github/callback/", {"installation_id": 4242, "code": "c1", "state": state}
    )
    assert response.status_code == 409


def test_install_request_awaiting_approval(owner: Any, fake: FakeGitHub) -> None:
    api = _client_for(owner)
    state = _start_install(api)
    response = api.get("/api/github/callback/", {"setup_action": "request", "state": state})
    assert response.status_code == 202
    assert not GitHubInstallation.objects.exists()


# -- installations and repositories --------------------------------------------------------------


def test_installations_are_org_scoped(owner: Any) -> None:
    mine = GitHubInstallationFactory(organization=_org(owner))
    GitHubInstallationFactory()
    response = _client_for(owner).get("/api/github/installations/")
    assert [i["id"] for i in response.json()["results"]] == [mine.pk]


def test_available_repositories_show_connected_flag(owner: Any, fake: FakeGitHub) -> None:
    inst = GitHubInstallationFactory(organization=_org(owner))
    RepositoryFactory(installation=inst, github_repository_id=1)
    fake.repos[inst.installation_id] = [
        RepositoryInfo(1, "a", "acme/a", "main"),
        RepositoryInfo(2, "b", "acme/b", "dev"),
    ]
    response = _client_for(owner).get(f"/api/github/installations/{inst.pk}/repositories/")
    assert response.status_code == 200
    assert [(r["github_repository_id"], r["connected"]) for r in response.json()] == [
        (1, True),
        (2, False),
    ]


def test_other_orgs_installation_repositories_are_hidden(owner: Any, fake: FakeGitHub) -> None:
    other = GitHubInstallationFactory()
    response = _client_for(owner).get(f"/api/github/installations/{other.pk}/repositories/")
    assert response.status_code == 404


def test_connect_creates_the_repository(owner: Any, fake: FakeGitHub) -> None:
    inst = GitHubInstallationFactory(organization=_org(owner))
    fake.repos[inst.installation_id] = [RepositoryInfo(2, "b", "acme/b", "dev")]
    response = _client_for(owner).post(
        "/api/repositories/connect/",
        {"installation": inst.pk, "github_repository_id": 2},
        format="json",
    )
    assert response.status_code == 201, response.content
    repo = Repository.objects.get(github_repository_id=2)
    assert (repo.full_name, repo.default_branch, repo.organization) == (
        "acme/b",
        "dev",
        _org(owner),
    )


def test_connect_refuses_repos_the_installation_cannot_see(owner: Any, fake: FakeGitHub) -> None:
    inst = GitHubInstallationFactory(organization=_org(owner))
    response = _client_for(owner).post(
        "/api/repositories/connect/",
        {"installation": inst.pk, "github_repository_id": 99},
        format="json",
    )
    assert response.status_code == 400
    assert not Repository.objects.exists()


def test_connect_with_another_orgs_installation_is_404(owner: Any, fake: FakeGitHub) -> None:
    other = GitHubInstallationFactory()
    fake.repos[other.installation_id] = [RepositoryInfo(2, "b", "acme/b", "dev")]
    response = _client_for(owner).post(
        "/api/repositories/connect/",
        {"installation": other.pk, "github_repository_id": 2},
        format="json",
    )
    assert response.status_code == 404


def test_developers_cannot_connect_or_disconnect(fake: FakeGitHub) -> None:
    member = OrganizationMemberFactory(role=Role.DEVELOPER)
    inst = GitHubInstallationFactory(organization=member.organization)
    repo = RepositoryFactory(installation=inst)
    fake.repos[inst.installation_id] = [RepositoryInfo(2, "b", "acme/b", "dev")]
    api = _client_for(member.user)
    assert (
        api.post(
            "/api/repositories/connect/",
            {"installation": inst.pk, "github_repository_id": 2},
            format="json",
        ).status_code
        == 403
    )
    assert api.delete(f"/api/repositories/{repo.pk}/").status_code == 403


def test_repository_connected_elsewhere_is_refused(owner: Any, fake: FakeGitHub) -> None:
    RepositoryFactory(github_repository_id=2)
    inst = GitHubInstallationFactory(organization=_org(owner))
    fake.repos[inst.installation_id] = [RepositoryInfo(2, "b", "acme/b", "dev")]
    response = _client_for(owner).post(
        "/api/repositories/connect/",
        {"installation": inst.pk, "github_repository_id": 2},
        format="json",
    )
    assert response.status_code == 409


def test_disconnect_then_reconnect(owner: Any, fake: FakeGitHub) -> None:
    inst = GitHubInstallationFactory(organization=_org(owner))
    repo = RepositoryFactory(installation=inst, github_repository_id=2)
    fake.repos[inst.installation_id] = [RepositoryInfo(2, "b", "acme/b", "main")]
    api = _client_for(owner)
    assert api.delete(f"/api/repositories/{repo.pk}/").status_code == 204
    repo.refresh_from_db()
    assert repo.is_active is False
    assert api.get("/api/repositories/").json()["results"] == []
    again = api.post(
        "/api/repositories/connect/",
        {"installation": inst.pk, "github_repository_id": 2},
        format="json",
    )
    assert again.status_code == 200
    repo.refresh_from_db()
    assert repo.is_active is True


def test_disconnect_other_orgs_repository_is_404(owner: Any) -> None:
    repo = RepositoryFactory()
    assert _client_for(owner).delete(f"/api/repositories/{repo.pk}/").status_code == 404
