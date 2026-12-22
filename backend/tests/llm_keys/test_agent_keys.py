"""BYOK in the agent: which key pays for a run, recorded on the investigation; a failing chosen
key fails the run clearly with no fallback; the key never reaches state, logs or messages.

Order: the individual key of the user who started/retried the run, else the organization's
key, else BuildFix's key. Webhook runs have no starting user.
"""

from typing import Any

import httpx2
import pytest
from django.test import override_settings
from pydantic import BaseModel
from rest_framework.test import APIClient

from apps.agent_service import runner as agent_runner
from apps.agent_service import services as agent_services
from apps.agent_service.llm.base import LLMError
from apps.agent_service.llm.openai_client import OpenAIClient
from apps.investigations.models import Investigation, LLMKeySource
from apps.investigations.models import InvestigationStatus as S
from apps.llm_keys import services
from apps.llm_keys.models import KeyScope, LLMKey
from apps.organizations.models import Role
from tests.factories import (
    InvestigationFactory,
    OrganizationMemberFactory,
    RepositoryFactory,
    UserFactory,
)

pytestmark = pytest.mark.django_db
ORG_KEY = "sk-proj-" + "Org1" * 12
MY_KEY = "sk-proj-" + "Mine" * 12
PLATFORM_KEY = "sk-platform-" + "P" * 40


@pytest.fixture
def investigation() -> Investigation:
    return InvestigationFactory(repository=RepositoryFactory(), status=S.PENDING)


def org_of(inv: Investigation) -> Any:
    return inv.repository.organization


def org_key(inv: Investigation) -> LLMKey:
    org = org_of(inv)
    return services.store_key(
        actor=org.owner, scope=KeyScope.ORGANIZATION, organization=org, api_key=ORG_KEY
    )


def personal_key(user: Any, api_key: str = MY_KEY) -> LLMKey:
    return services.store_key(
        actor=user, scope=KeyScope.PERSONAL, organization=None, api_key=api_key
    )


# --- which key -------------------------------------------------------------------------------


@override_settings(OPENAI_API_KEY=PLATFORM_KEY)
def test_no_keys_means_buildfix_pays(investigation: Investigation) -> None:
    resolved = services.resolve_for(investigation)
    assert resolved.source == LLMKeySource.PLATFORM and resolved.api_key == PLATFORM_KEY


def test_a_webhook_run_uses_the_organizations_key(investigation: Investigation) -> None:
    row = org_key(investigation)
    resolved = services.resolve_for(investigation)
    assert (resolved.source, resolved.api_key, resolved.row_id) == (
        LLMKeySource.ORGANIZATION,
        ORG_KEY,
        row.pk,
    )


def test_someone_elses_individual_key_is_never_used(investigation: Investigation) -> None:
    personal_key(UserFactory())
    org_key(investigation)
    assert services.resolve_for(investigation).source == LLMKeySource.ORGANIZATION


def test_a_retry_uses_the_retrying_users_individual_key_first(
    investigation: Investigation,
) -> None:
    me = OrganizationMemberFactory(organization=org_of(investigation), role=Role.DEVELOPER).user
    org_key(investigation)
    personal_key(me)
    investigation.started_by = me
    investigation.save()
    resolved = services.resolve_for(investigation)
    assert (resolved.source, resolved.api_key, resolved.user_id) == (
        LLMKeySource.PERSONAL,
        MY_KEY,
        me.pk,
    )


def test_a_retry_by_someone_without_a_key_uses_the_organizations(
    investigation: Investigation,
) -> None:
    investigation.started_by = OrganizationMemberFactory(organization=org_of(investigation)).user
    investigation.save()
    org_key(investigation)
    assert services.resolve_for(investigation).source == LLMKeySource.ORGANIZATION


def test_an_unreadable_chosen_key_fails_with_no_fallback(investigation: Investigation) -> None:
    row = org_key(investigation)
    LLMKey.objects.filter(pk=row.pk).update(ciphertext=b"v1" + b"\0" * 40)
    with override_settings(OPENAI_API_KEY=PLATFORM_KEY), pytest.raises(services.KeyUnusable):
        services.resolve_for(investigation)


def test_resolved_keys_dont_show_the_key_in_their_repr(investigation: Investigation) -> None:
    org_key(investigation)
    assert ORG_KEY not in repr(services.resolve_for(investigation))


# --- the run ----------------------------------------------------------------------------------


class Built:
    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> Built:
    """Capture how the agent's OpenAI client is built, and stop before the graph runs."""
    record = Built()

    class Client:
        def __init__(self, **kwargs: Any) -> None:
            record.kwargs = kwargs

    monkeypatch.setattr("apps.agent_service.llm.openai_client.OpenAIClient", Client)
    monkeypatch.setattr("apps.github_integration.factory.get_github_client", lambda: object())
    monkeypatch.setattr(agent_services, "run_agent", lambda _id, deps: {"done": True})
    return record


def test_the_run_uses_the_resolved_key_and_records_its_source(
    investigation: Investigation, built: Built
) -> None:
    org_key(investigation)
    agent_services.execute_investigation(investigation.pk)
    assert built.kwargs["api_key"] == ORG_KEY
    assert built.kwargs["key_label"] == "the organization's OpenAI key"
    investigation.refresh_from_db()
    assert investigation.llm_key_source == LLMKeySource.ORGANIZATION
    assert investigation.llm_key_user is None


@override_settings(OPENAI_API_KEY=PLATFORM_KEY)
def test_a_platform_run_records_platform(investigation: Investigation, built: Built) -> None:
    agent_services.execute_investigation(investigation.pk)
    assert built.kwargs["api_key"] == PLATFORM_KEY and built.kwargs["key_label"] is None
    investigation.refresh_from_db()
    assert investigation.llm_key_source == LLMKeySource.PLATFORM


def test_an_unreadable_key_fails_the_investigation_clearly(
    investigation: Investigation, built: Built
) -> None:
    row = org_key(investigation)
    LLMKey.objects.filter(pk=row.pk).update(ciphertext=b"v1" + b"\0" * 40)
    with override_settings(OPENAI_API_KEY=PLATFORM_KEY):
        result = agent_services.execute_investigation(investigation.pk)
    assert result["status"] == S.FAILED
    investigation.refresh_from_db()
    assert investigation.status == S.FAILED
    assert "organization's OpenAI key" in investigation.status_reason
    assert "Settings" in investigation.status_reason
    assert built.kwargs == {}  # no client was built: nothing ran on BuildFix's key


def test_state_never_holds_the_key(investigation: Investigation) -> None:
    org_key(investigation)
    state = agent_runner.initial_state(investigation)
    assert ORG_KEY not in str(state)


# --- the OpenAI client: a rejected user key is a clear, recorded failure -----------------------


class Answer(BaseModel):
    ok: bool


def failing_client(status: int, code: str = "", **kw: Any) -> OpenAIClient:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            status,
            json={"error": {"message": f"Incorrect API key provided: {MY_KEY}", "code": code}},
        )

    return OpenAIClient(
        api_key=MY_KEY,
        model="gpt-test",
        max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
        **kw,
    )


@pytest.mark.parametrize(("status", "code"), [(401, ""), (403, ""), (429, "insufficient_quota")])
def test_a_rejected_user_key_raises_a_clear_error_and_is_recorded(status: int, code: str) -> None:
    seen: list[str] = []
    client = failing_client(
        status, code, key_label="the organization's OpenAI key", on_key_error=seen.append
    )
    with pytest.raises(LLMError) as exc:
        client.structured(system="S", user="U", schema=Answer, effort="low")
    message = str(exc.value)
    assert message.startswith(f"OpenAI rejected the organization's OpenAI key ({status})")
    assert "Settings" in message
    assert MY_KEY not in message and exc.value.__cause__ is None  # nothing echoed or chained
    assert seen == [message]


def test_ordinary_rate_limits_are_not_blamed_on_the_key() -> None:
    seen: list[str] = []
    client = failing_client(429, "rate_limit_exceeded", key_label="x", on_key_error=seen.append)
    with pytest.raises(LLMError) as exc:
        client.structured(system="S", user="U", schema=Answer, effort="low")
    assert seen == [] and "rejected" not in str(exc.value)


def test_platform_key_errors_keep_their_old_message() -> None:
    with pytest.raises(LLMError) as exc:
        failing_client(401).structured(system="S", user="U", schema=Answer, effort="low")
    assert str(exc.value).startswith("OpenAI API error 401")


def test_a_key_failure_during_a_run_marks_the_key(investigation: Investigation) -> None:
    row = org_key(investigation)
    services.record_failure(row.pk, "OpenAI rejected the organization's OpenAI key (401).")
    row.refresh_from_db()
    assert row.last_error.startswith("OpenAI rejected") and row.last_checked_at is not None


# --- retries record who started them --------------------------------------------------------


def test_a_retry_records_who_started_it(
    monkeypatch: pytest.MonkeyPatch, django_capture_on_commit_callbacks: Any
) -> None:
    from apps.agent_service import tasks as agent_tasks

    monkeypatch.setattr(agent_tasks.run_investigation, "delay", lambda _id: None)
    inv = InvestigationFactory(status=S.FAILED)
    user = UserFactory()
    OrganizationMemberFactory(
        organization=org_of(inv), user=user, role=Role.ADMIN
    )  # audit_1 L1: retry needs owner/admin
    api = APIClient()
    api.force_authenticate(user)
    with django_capture_on_commit_callbacks(execute=True):
        assert api.post(f"/api/investigations/{inv.pk}/retry/").status_code == 202
    inv.refresh_from_db()
    assert inv.started_by == user


# --- the investigation page shows who paid, never the key ----------------------------------------


def test_investigation_detail_shows_which_key_paid(investigation: Investigation) -> None:
    owner = org_of(investigation).owner
    api = APIClient()
    api.force_authenticate(owner)
    body = api.get(f"/api/investigations/{investigation.pk}/").json()
    assert body["llm_key"] == {"kind": "", "name": "", "user": ""}  # not run yet

    me = OrganizationMemberFactory(organization=org_of(investigation)).user
    Investigation.objects.filter(pk=investigation.pk).update(
        llm_key_source=LLMKeySource.PERSONAL, llm_key_user=me
    )
    body = api.get(f"/api/investigations/{investigation.pk}/").json()
    assert body["llm_key"] == {"kind": "personal", "name": "Individual key", "user": me.email}

    Investigation.objects.filter(pk=investigation.pk).update(
        llm_key_source=LLMKeySource.ORGANIZATION, llm_key_user=None
    )
    body = api.get(f"/api/investigations/{investigation.pk}/").json()
    assert body["llm_key"] == {"kind": "organization", "name": "Organization key", "user": ""}
    assert ORG_KEY not in str(body) and MY_KEY not in str(body)
