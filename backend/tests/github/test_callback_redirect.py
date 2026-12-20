"""The install callback sends the browser back to the frontend (PLAN Phase 5)."""

from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import override_settings

from apps.github_integration.models import GitHubInstallation
from tests.factories import GitHubInstallationFactory, OrganizationFactory
from tests.github.test_install_and_connect import FakeGitHub, _client_for, _start_install

pytestmark = pytest.mark.django_db

FRONTEND = "http://localhost:3000"


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    gh = FakeGitHub()
    monkeypatch.setattr("apps.github_integration.services.github", lambda: gh)
    return gh


@pytest.fixture
def owner() -> Any:
    return OrganizationFactory().owner


def _location(response: Any) -> tuple[str, dict[str, list[str]]]:
    assert response.status_code == 302, response.content
    url = urlsplit(response["Location"])
    return f"{url.scheme}://{url.netloc}{url.path}", parse_qs(url.query)


@override_settings(FRONTEND_URL=FRONTEND)
def test_success_redirects_to_settings(owner: Any, fake: FakeGitHub) -> None:
    api = _client_for(owner)
    state = _start_install(api)
    response = api.get(
        "/api/github/callback/", {"installation_id": 4242, "code": "c1", "state": state}
    )
    where, query = _location(response)
    assert where == f"{FRONTEND}/settings"
    assert query == {"github": ["installed"]}
    assert GitHubInstallation.objects.filter(installation_id=4242).exists()


@override_settings(FRONTEND_URL=FRONTEND)
def test_install_request_redirects_with_requested(owner: Any, fake: FakeGitHub) -> None:
    api = _client_for(owner)
    state = _start_install(api)
    response = api.get("/api/github/callback/", {"setup_action": "request", "state": state})
    assert _location(response)[1] == {"github": ["requested"]}


@override_settings(FRONTEND_URL=FRONTEND)
@pytest.mark.parametrize(
    ("setup", "code"),
    [
        ("tampered_state", "state"),
        ("no_access", "no_access"),
        ("bad_code", "verify_failed"),
        ("other_org", "linked_elsewhere"),
    ],
)
def test_errors_redirect_with_a_fixed_code(
    owner: Any, fake: FakeGitHub, setup: str, code: str
) -> None:
    api = _client_for(owner)
    state = _start_install(api)
    params: dict[str, Any] = {"installation_id": 4242, "code": "c1", "state": state}
    if setup == "tampered_state":
        params["state"] = state + "x"
    elif setup == "no_access":
        fake.user_installations = {1}
    elif setup == "bad_code":
        params["code"] = "bad"
    elif setup == "other_org":
        GitHubInstallationFactory(installation_id=4242)
    where, query = _location(api.get("/api/github/callback/", params))
    assert where == f"{FRONTEND}/settings"
    # Only a fixed code travels in the URL, never GitHub's or our message text.
    assert query == {"github_error": [code]}


@override_settings(FRONTEND_URL=FRONTEND)
def test_format_json_keeps_the_json_response(owner: Any, fake: FakeGitHub) -> None:
    api = _client_for(owner)
    state = _start_install(api)
    response = api.get(
        "/api/github/callback/",
        {"installation_id": 4242, "code": "c1", "state": state, "format": "json"},
    )
    assert response.status_code == 201
    assert response.json()["installation_id"] == 4242


def test_without_frontend_url_the_callback_returns_json(owner: Any, fake: FakeGitHub) -> None:
    api = _client_for(owner)
    state = _start_install(api)
    response = api.get(
        "/api/github/callback/", {"installation_id": 4242, "code": "c1", "state": state}
    )
    assert response.status_code == 201
