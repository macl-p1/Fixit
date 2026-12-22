"""OpenRouter as a second provider for user-supplied keys (owner's request, 2026-12-22).

A stored key has a provider (openai | openrouter) and, for OpenRouter, a model ID. The run's
client talks to https://openrouter.ai/api/v1 through the same OpenAI SDK (OpenRouter speaks the
Responses API), with the chosen model. The plaintext key rules are unchanged."""

from typing import Any

import httpx
import openai
import pytest
from django.test import override_settings
from rest_framework.test import APIClient

from apps.agent_service import services as agent_services
from apps.investigations.models import Investigation, LLMKeySource
from apps.investigations.models import InvestigationStatus as S
from apps.llm_keys import services
from apps.llm_keys.models import KeyScope, LLMKey, Provider
from tests.factories import InvestigationFactory, OrganizationFactory, RepositoryFactory

pytestmark = pytest.mark.django_db
URL = "/api/llm-keys/"
OR_KEY = "sk-or-v1-" + "ab12" * 16
OPENAI_KEY = "sk-proj-" + "Zz9" * 15 + "wxyz"


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    """Both provider checks replaced: records (provider, key, model) and accepts."""
    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(services, "openai_check", lambda k, m: calls.append(("openai", k, m)))
    monkeypatch.setattr(
        services, "openrouter_check", lambda k, m: calls.append(("openrouter", k, m))
    )
    return calls


def _api(user: Any) -> APIClient:
    api = APIClient()
    api.force_authenticate(user)
    return api


# -- shapes ----------------------------------------------------------------------------------------


def test_key_shapes_depend_on_the_provider() -> None:
    assert services.normalize(OR_KEY, Provider.OPENROUTER) == OR_KEY
    assert services.normalize(OPENAI_KEY, Provider.OPENAI) == OPENAI_KEY
    with pytest.raises(services.InvalidKey, match="OpenRouter"):
        services.normalize(OPENAI_KEY, Provider.OPENROUTER)
    with pytest.raises(services.InvalidKey, match="OpenRouter key"):
        services.normalize(OR_KEY, Provider.OPENAI)  # pasted into the wrong provider


@pytest.mark.parametrize(
    "model", ["z-ai/glm-5.3:free", "openai/gpt-5.4-mini", "meta-llama/llama-4:free"]
)
def test_valid_openrouter_model_ids(model: str) -> None:
    assert services.normalize_model(model, Provider.OPENROUTER) == model


@pytest.mark.parametrize(
    "model", ["", "glm-5.3", "z-ai/glm 5.3", "../../etc", "z-ai/" + "x" * 300, "https://x/y"]
)
def test_invalid_openrouter_model_ids(model: str) -> None:
    if model == "":
        assert services.normalize_model(model, Provider.OPENROUTER) == "z-ai/glm-5.3:free"
        return
    with pytest.raises(services.InvalidKey):
        services.normalize_model(model, Provider.OPENROUTER)


# -- the OpenRouter check ---------------------------------------------------------------------------


def _status_error(status: int) -> openai.APIStatusError:
    request = httpx.Request("GET", "https://openrouter.ai/api/v1/key")
    cls = {401: openai.AuthenticationError, 403: openai.PermissionDeniedError}.get(
        status, openai.APIStatusError
    )
    return cls("x", response=httpx.Response(status, request=request), body={})


def test_openrouter_check_maps_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    class FakeOpenAI:
        def __init__(self, **kwargs: Any) -> None:
            seen.update(kwargs)

        def get(self, path: str, **kwargs: Any) -> Any:
            seen["path"] = path
            raise seen["error"]

    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    seen["error"] = _status_error(401)
    with pytest.raises(services.KeyCheckFailed, match="OpenRouter rejected"):
        services.openrouter_check(OR_KEY, "z-ai/glm-5.3:free")
    assert seen["base_url"] == "https://openrouter.ai/api/v1"
    assert seen["path"] == "/key"
    seen["error"] = openai.APIConnectionError(request=httpx.Request("GET", "https://x"))
    with pytest.raises(services.KeyUnverified):
        services.openrouter_check(OR_KEY, "z-ai/glm-5.3:free")


# -- saving through the API -------------------------------------------------------------------------


def test_an_openrouter_key_is_saved_with_its_model(checks: list[tuple[str, str, str]]) -> None:
    owner = OrganizationFactory().owner
    response = _api(owner).post(
        URL,
        {
            "scope": "personal",
            "provider": "openrouter",
            "model": "z-ai/glm-5.3:free",
            "api_key": OR_KEY,
        },
        format="json",
    )
    assert response.status_code == 201, response.content
    assert checks == [("openrouter", OR_KEY, "z-ai/glm-5.3:free")]
    row = LLMKey.objects.get()
    assert (row.provider, row.model) == ("openrouter", "z-ai/glm-5.3:free")
    body = response.json()
    assert body["provider"] == "openrouter" and body["model"] == "z-ai/glm-5.3:free"
    assert OR_KEY not in str(body)


def test_openai_stays_the_default_provider(checks: list[tuple[str, str, str]]) -> None:
    owner = OrganizationFactory().owner
    response = _api(owner).post(URL, {"scope": "personal", "api_key": OPENAI_KEY}, format="json")
    assert response.status_code == 201, response.content
    row = LLMKey.objects.get()
    assert (row.provider, row.model) == ("openai", "")


def test_a_bad_model_id_is_refused_before_any_check(checks: list[tuple[str, str, str]]) -> None:
    owner = OrganizationFactory().owner
    response = _api(owner).post(
        URL,
        {"scope": "personal", "provider": "openrouter", "model": "not a model", "api_key": OR_KEY},
        format="json",
    )
    assert response.status_code == 400
    assert checks == [] and not LLMKey.objects.exists()


# -- the run ------------------------------------------------------------------------------------------


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    record: dict[str, Any] = {}

    class Client:
        def __init__(self, **kwargs: Any) -> None:
            record.update(kwargs)

    monkeypatch.setattr("apps.agent_service.llm.openai_client.OpenAIClient", Client)
    monkeypatch.setattr("apps.github_integration.factory.get_github_client", lambda: object())
    monkeypatch.setattr(agent_services, "run_agent", lambda _id, deps: {"done": True})
    return record


@override_settings(LLM_RATE_LIMIT_WAIT_SECONDS=300)
def test_a_run_paid_by_an_openrouter_key_uses_openrouter(built: dict[str, Any]) -> None:
    inv: Investigation = InvestigationFactory(repository=RepositoryFactory(), status=S.PENDING)
    org = inv.repository.organization
    services.store_key(
        actor=org.owner,
        scope=KeyScope.ORGANIZATION,
        organization=org,
        api_key=OR_KEY,
        provider=Provider.OPENROUTER,
        model="z-ai/glm-5.3:free",
    )
    agent_services.execute_investigation(inv.pk)
    assert built["api_key"] == OR_KEY
    assert built["base_url"] == "https://openrouter.ai/api/v1"
    assert built["model"] == "z-ai/glm-5.3:free"
    assert built["key_label"] == "the organization's OpenRouter key"
    assert built["rate_limit_wait_budget"] == 300  # waits out free-tier 429s
    inv.refresh_from_db()
    assert inv.llm_key_source == LLMKeySource.ORGANIZATION


@override_settings(OPENAI_API_KEY="sk-platform-" + "P" * 40, BUILDFIX_LLM_MODEL="gpt-5.4-mini")
def test_platform_runs_still_use_openai(built: dict[str, Any]) -> None:
    inv: Investigation = InvestigationFactory(repository=RepositoryFactory(), status=S.PENDING)
    agent_services.execute_investigation(inv.pk)
    assert built.get("base_url") is None
    assert built["model"] == "gpt-5.4-mini"
    assert built.get("rate_limit_wait_budget", 0) == 0  # OpenAI: unchanged


# -- per-step models (2026-12-22) -------------------------------------------------------------


@pytest.fixture
def clients(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    made: list[dict[str, Any]] = []

    class Client:
        def __init__(self, **kwargs: Any) -> None:
            made.append(kwargs)

    monkeypatch.setattr("apps.agent_service.llm.openai_client.OpenAIClient", Client)
    monkeypatch.setattr("apps.agent_service.llm.chat_client.ChatCompletionsClient", Client)
    monkeypatch.setattr("apps.github_integration.factory.get_github_client", lambda: object())
    return made


@override_settings(
    OPENAI_API_KEY="sk-platform-" + "P" * 40,
    BUILDFIX_LLM_MODEL="gpt-5.4-mini",
    BUILDFIX_LLM_STRONG_MODEL="gpt-5.5",
)
def test_platform_runs_get_a_strong_client_for_reasoning(clients: list[dict[str, Any]]) -> None:
    from apps.agent_service.runner import default_deps

    deps = default_deps(None)
    assert [c["model"] for c in clients] == ["gpt-5.4-mini", "gpt-5.5"]
    assert deps.strong_llm is not None


@override_settings(OPENAI_API_KEY="sk-platform-" + "P" * 40, BUILDFIX_LLM_STRONG_MODEL="")
def test_no_strong_model_means_one_client(clients: list[dict[str, Any]]) -> None:
    from apps.agent_service.runner import default_deps

    deps = default_deps(None)
    assert len(clients) == 1 and deps.strong_llm is None


def test_a_key_can_name_its_strong_model(
    checks: list[tuple[str, str, str]], clients: list[dict[str, Any]]
) -> None:
    from apps.agent_service.runner import default_deps

    owner = OrganizationFactory().owner
    response = _api(owner).post(
        URL,
        {
            "scope": "personal",
            "provider": "openrouter",
            "model": "z-ai/glm-5.3:free",
            "strong_model": "z-ai/glm-5.3",
            "api_key": OR_KEY,
        },
        format="json",
    )
    assert response.status_code == 201, response.content
    assert response.json()["strong_model"] == "z-ai/glm-5.3"
    inv: Investigation = InvestigationFactory(repository=RepositoryFactory(), status=S.PENDING)
    inv.started_by = owner
    inv.save(update_fields=["started_by"])
    default_deps(services.resolve_for(inv))
    assert [c["model"] for c in clients] == ["z-ai/glm-5.3:free", "z-ai/glm-5.3"]


def test_a_bad_strong_model_is_refused(checks: list[tuple[str, str, str]]) -> None:
    owner = OrganizationFactory().owner
    response = _api(owner).post(
        URL,
        {
            "scope": "personal",
            "provider": "openrouter",
            "strong_model": "bad model",
            "api_key": OR_KEY,
        },
        format="json",
    )
    assert response.status_code == 400 and not LLMKey.objects.exists()
