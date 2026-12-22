"""BYOK API: /api/llm-keys/ (list, save), /api/llm-keys/<id>/ (delete), /<id>/check/.

A key is either individual ("personal": the user's own) or organization-scoped (owners and
admins only). It is checked against OpenAI before it is stored (a stand-in here), stored only
encrypted, and never returned: responses carry "sk-…" plus the last four characters at most.
"""

from typing import Any

import pytest
from django.conf import settings
from rest_framework.test import APIClient

from apps.llm_keys import services
from apps.llm_keys.crypto import decrypt
from apps.llm_keys.models import KeyScope, LLMKey
from apps.organizations.models import Role
from tests.factories import OrganizationFactory, OrganizationMemberFactory, UserFactory

pytestmark = pytest.mark.django_db
URL = "/api/llm-keys/"
KEY = "sk-proj-" + "Zz9" * 15 + "wxyz"
KEY2 = "sk-proj-" + "Qq7" * 15 + "abcd"


class _Calls(list[tuple[str, str]]):
    def __init__(self) -> None:
        super().__init__()
        self.state: dict[str, Exception | None] = {"error": None}


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch) -> _Calls:
    """The OpenAI check, replaced: records (key, model) and accepts unless told otherwise."""
    calls = _Calls()
    state = calls.state

    def fake(api_key: str, model: str) -> None:
        calls.append((api_key, model))
        if state["error"] is not None:
            raise state["error"]

    monkeypatch.setattr(services, "openai_check", fake)
    return calls


def client_for(user: Any) -> APIClient:
    api = APIClient()
    api.force_authenticate(user)
    return api


@pytest.fixture
def org_owner() -> Any:
    return OrganizationFactory().owner


def org_of(user: Any) -> Any:
    return user.memberships.get().organization


def save(user: Any, scope: str, api_key: str = KEY, organization: int | None = None) -> Any:
    body: dict[str, Any] = {"scope": scope, "api_key": api_key}
    if organization is not None:
        body["organization"] = organization
    return client_for(user).post(URL, body, format="json")


def no_secret(payload: Any) -> None:
    text = str(payload)
    assert KEY not in text and KEY2 not in text and "ciphertext" not in text


# --- saving -------------------------------------------------------------------------------------


def test_an_individual_key_is_checked_stored_encrypted_and_never_returned(
    checks: Any, org_owner: Any
) -> None:
    response = save(org_owner, "personal")
    assert response.status_code == 201, response.content
    body = response.json()
    no_secret(body)
    assert body["scope"] == "personal" and body["organization"] is None
    assert body["display"] == "sk-…wxyz"
    assert checks == [(KEY, settings.BUILDFIX_LLM_MODEL)]
    row = LLMKey.objects.get()
    assert row.user == org_owner and row.organization is None
    assert KEY.encode() not in bytes(row.ciphertext)
    assert decrypt(row.ciphertext, f"user:{org_owner.pk}") == KEY


def test_an_organization_key_needs_an_owner_or_admin(checks: Any, org_owner: Any) -> None:
    org = org_of(org_owner)
    admin = OrganizationMemberFactory(organization=org, role=Role.ADMIN).user
    developer = OrganizationMemberFactory(organization=org, role=Role.DEVELOPER).user
    assert save(developer, "organization", organization=org.pk).status_code == 403
    assert save(admin, "organization", organization=org.pk).status_code == 201
    row = LLMKey.objects.get()
    assert row.organization == org and row.user is None and row.created_by == admin
    assert decrypt(row.ciphertext, f"org:{org.pk}") == KEY


def test_another_organizations_key_cannot_be_set(checks: Any, org_owner: Any) -> None:
    stranger_org = OrganizationFactory()
    response = save(org_owner, "organization", organization=stranger_org.pk)
    assert response.status_code in (403, 404)
    assert not LLMKey.objects.exists() and checks == []


def test_saving_again_replaces_the_key(checks: Any, org_owner: Any) -> None:
    save(org_owner, "personal")
    response = save(org_owner, "personal", api_key=KEY2)
    assert response.status_code == 201
    row = LLMKey.objects.get()
    assert decrypt(row.ciphertext, f"user:{org_owner.pk}") == KEY2
    assert response.json()["display"] == "sk-…abcd"


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "not-a-key",
        "sk-short",
        "sk-" + "x" * 300,
        f"{KEY} extra",
        "sk-proj-abc$%^&*()_+=12345678901234",
    ],
)
def test_malformed_keys_are_refused_without_calling_openai(
    checks: Any, org_owner: Any, bad: str
) -> None:
    response = save(org_owner, "personal", api_key=bad)
    assert response.status_code == 400
    assert checks == [] and not LLMKey.objects.exists()
    no_secret(response.json())


def test_a_key_openai_rejects_is_not_stored(checks: Any, org_owner: Any) -> None:
    checks.state["error"] = services.KeyCheckFailed("OpenAI rejected this key (401).")
    response = save(org_owner, "personal")
    assert response.status_code == 400
    assert response.json() == {"detail": "OpenAI rejected this key (401).", "code": "key_rejected"}
    assert not LLMKey.objects.exists()


def test_when_openai_is_unreachable_nothing_is_stored(checks: Any, org_owner: Any) -> None:
    checks.state["error"] = services.KeyUnverified("Couldn't reach OpenAI to check the key.")
    response = save(org_owner, "personal")
    assert response.status_code == 503
    assert not LLMKey.objects.exists()


@pytest.mark.parametrize(
    "body",
    [
        {"scope": "organization", "api_key": KEY},  # no organization
        {"scope": "personal", "api_key": KEY, "organization": 1},  # personal + organization
        {"scope": "team", "api_key": KEY},
        {"scope": "personal"},
    ],
)
def test_malformed_requests(checks: Any, org_owner: Any, body: dict[str, Any]) -> None:
    assert client_for(org_owner).post(URL, body, format="json").status_code == 400
    assert not LLMKey.objects.exists()


def test_anonymous_users_get_nothing(checks: Any) -> None:
    assert APIClient().get(URL).status_code in (401, 403)
    assert APIClient().post(URL, {"scope": "personal", "api_key": KEY}).status_code in (401, 403)


def test_changes_need_csrf_with_a_session(checks: Any, org_owner: Any) -> None:
    api = APIClient(enforce_csrf_checks=True)
    api.force_login(org_owner)
    response = api.post(URL, {"scope": "personal", "api_key": KEY}, format="json")
    assert response.status_code == 403
    assert not LLMKey.objects.exists()


# --- listing ------------------------------------------------------------------------------------


def test_listing_shows_my_key_and_my_organizations_keys_only(checks: Any) -> None:
    me = OrganizationFactory().owner
    my_org = org_of(me)
    team = OrganizationFactory()
    OrganizationMemberFactory(organization=team, user=me, role=Role.DEVELOPER)
    stranger = OrganizationFactory().owner
    save(me, "personal")
    save(me, "organization", organization=my_org.pk)
    save(team.owner, "organization", api_key=KEY2, organization=team.pk)
    save(stranger, "personal", api_key=KEY2)
    save(stranger, "organization", api_key=KEY2, organization=org_of(stranger).pk)

    body = client_for(me).get(URL).json()
    no_secret(body)
    seen = {(k["scope"], k["organization"] and k["organization"]["id"]) for k in body["keys"]}
    assert seen == {("personal", None), ("organization", my_org.pk), ("organization", team.pk)}
    can_manage = {
        k["organization"]["id"]: k["can_manage"] for k in body["keys"] if k["organization"]
    }
    assert can_manage == {my_org.pk: True, team.pk: False}
    for key in body["keys"]:
        assert set(key) == {
            "id",
            "scope",
            "organization",
            "provider",
            "model",
            "strong_model",
            "display",
            "created_by",
            "created_at",
            "updated_at",
            "last_checked_at",
            "last_error",
            "can_manage",
        }
    assert body["platform_key_available"] is False  # tests run without OPENAI_API_KEY


# --- deleting and re-checking ---------------------------------------------------------------------


def test_only_the_owner_of_a_personal_key_can_delete_it(checks: Any) -> None:
    me = OrganizationFactory().owner
    other = OrganizationFactory().owner
    save(me, "personal")
    row = LLMKey.objects.get()
    assert client_for(other).delete(f"{URL}{row.pk}/").status_code == 404
    assert client_for(me).delete(f"{URL}{row.pk}/").status_code == 204
    assert not LLMKey.objects.exists()


def test_organization_keys_are_deleted_by_admins_not_developers(
    checks: Any, org_owner: Any
) -> None:
    org = org_of(org_owner)
    developer = OrganizationMemberFactory(organization=org, role=Role.DEVELOPER).user
    save(org_owner, "organization", organization=org.pk)
    row = LLMKey.objects.get()
    assert client_for(developer).delete(f"{URL}{row.pk}/").status_code == 403
    assert client_for(org_owner).delete(f"{URL}{row.pk}/").status_code == 204


def test_recheck_records_success_and_failure(checks: Any, org_owner: Any) -> None:
    save(org_owner, "personal")
    row = LLMKey.objects.get()
    ok = client_for(org_owner).post(f"{URL}{row.pk}/check/")
    assert ok.status_code == 200 and ok.json()["last_error"] == ""
    checks.state["error"] = services.KeyCheckFailed("OpenAI rejected this key (401).")
    bad = client_for(org_owner).post(f"{URL}{row.pk}/check/")
    assert bad.status_code == 200
    assert bad.json()["last_error"] == "OpenAI rejected this key (401)."
    assert checks[-1][0] == KEY  # checked the stored key, decrypted server-side
    no_secret(bad.json())


def test_strangers_cannot_check_or_see_a_key(checks: Any, org_owner: Any) -> None:
    save(org_owner, "organization", organization=org_of(org_owner).pk)
    row = LLMKey.objects.get()
    stranger = UserFactory()
    assert client_for(stranger).post(f"{URL}{row.pk}/check/").status_code == 404
    assert client_for(stranger).delete(f"{URL}{row.pk}/").status_code == 404


def test_the_stored_row_never_reveals_the_key() -> None:
    owner = OrganizationFactory().owner
    row = services.store_key(actor=owner, scope=KeyScope.PERSONAL, organization=None, api_key=KEY)
    assert KEY not in repr(row) and KEY not in str(row)


def test_saving_and_checking_are_throttled(
    checks: Any, org_owner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rest_framework.throttling import ScopedRateThrottle

    monkeypatch.setitem(ScopedRateThrottle.THROTTLE_RATES, "llm_key", "3/hour")
    save(org_owner, "personal")
    row = LLMKey.objects.get()
    codes = [save(org_owner, "personal").status_code for _ in range(2)]
    codes.append(client_for(org_owner).post(f"{URL}{row.pk}/check/").status_code)
    assert codes == [201, 201, 429]  # saves and checks share one budget
    assert client_for(org_owner).get(URL).status_code == 200  # reading isn't throttled
