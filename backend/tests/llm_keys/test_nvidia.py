"""NVIDIA (Nemotron 3 Ultra) as a third provider for user-supplied keys (owner's request,
2026-12-22). NVIDIA's hosted endpoint speaks Chat Completions only, so its runs use
``ChatCompletionsClient``."""

from typing import Any

import httpx
import openai
import pytest
from django.test import override_settings
from rest_framework.test import APIClient

from apps.agent_service import services as agent_services
from apps.agent_service.redact import redact, redact_code
from apps.investigations.models import Investigation
from apps.investigations.models import InvestigationStatus as S
from apps.llm_keys import services
from apps.llm_keys.models import KeyScope, LLMKey, Provider
from tests.factories import InvestigationFactory, OrganizationFactory, RepositoryFactory

pytestmark = pytest.mark.django_db
URL = "/api/llm-keys/"
NV_KEY = "nvapi-" + "Ab3_" * 16
NEMOTRON = "nvidia/nemotron-3-ultra-550b-a55b"


def test_nvidia_key_shapes() -> None:
    assert services.normalize(NV_KEY, Provider.NVIDIA) == NV_KEY
    with pytest.raises(services.InvalidKey, match="NVIDIA"):
        services.normalize("sk-proj-" + "x" * 30, Provider.NVIDIA)
    with pytest.raises(services.InvalidKey, match="NVIDIA key"):
        services.normalize(NV_KEY, Provider.OPENAI)  # pasted into the wrong provider


def test_nvidia_model_defaults_to_nemotron_ultra() -> None:
    assert services.normalize_model("", Provider.NVIDIA) == NEMOTRON
    assert services.normalize_model("nvidia/llama-3.3-nemotron-super-49b-v1", Provider.NVIDIA)
    with pytest.raises(services.InvalidKey):
        services.normalize_model("not a model", Provider.NVIDIA)


def test_nvidia_keys_are_redacted_everywhere() -> None:
    line = f"NVIDIA_API_KEY={NV_KEY} client = OpenAI(api_key='{NV_KEY}')"
    assert NV_KEY not in redact(line)
    assert NV_KEY not in redact_code(f"key = {NV_KEY}")  # even unquoted, in code


def test_nvidia_check_sends_one_tiny_request_and_maps_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    class FakeOpenAI:
        def __init__(self, **kwargs: Any) -> None:
            seen.update(kwargs)
            self.chat = self
            self.completions = self

        def create(self, **kwargs: Any) -> Any:
            seen["request"] = kwargs
            raise seen["error"]

    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    request = httpx.Request("POST", "https://integrate.api.nvidia.com/v1/chat/completions")
    seen["error"] = openai.AuthenticationError(
        "x", response=httpx.Response(401, request=request), body={}
    )
    with pytest.raises(services.KeyCheckFailed, match="NVIDIA rejected"):
        services.nvidia_check(NV_KEY, NEMOTRON)
    assert seen["base_url"] == "https://integrate.api.nvidia.com/v1"
    assert seen["request"]["model"] == NEMOTRON and seen["request"]["max_tokens"] == 1
    seen["error"] = openai.NotFoundError(
        "x", response=httpx.Response(404, request=request), body={}
    )
    with pytest.raises(services.KeyCheckFailed, match=NEMOTRON):
        services.nvidia_check(NV_KEY, NEMOTRON)
    seen["error"] = openai.APIConnectionError(request=request)
    with pytest.raises(services.KeyUnverified):
        services.nvidia_check(NV_KEY, NEMOTRON)


def test_an_nvidia_key_is_saved_through_the_api(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(services, "nvidia_check", lambda k, m: calls.append((k, m)))
    owner = OrganizationFactory().owner
    api = APIClient()
    api.force_authenticate(owner)
    response = api.post(
        URL, {"scope": "personal", "provider": "nvidia", "api_key": NV_KEY}, format="json"
    )
    assert response.status_code == 201, response.content
    assert calls == [(NV_KEY, NEMOTRON)]
    row = LLMKey.objects.get()
    assert (row.provider, row.model) == ("nvidia", NEMOTRON)
    assert row.display == "nvapi-…" + NV_KEY[-4:]
    assert NV_KEY not in str(response.json())


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    record: dict[str, Any] = {}

    def recorder(kind: str) -> Any:
        class Client:
            def __init__(self, **kwargs: Any) -> None:
                record.update(kwargs, kind=kind)

        return Client

    monkeypatch.setattr("apps.agent_service.llm.openai_client.OpenAIClient", recorder("responses"))
    monkeypatch.setattr(
        "apps.agent_service.llm.chat_client.ChatCompletionsClient", recorder("chat")
    )
    monkeypatch.setattr("apps.github_integration.factory.get_github_client", lambda: object())
    monkeypatch.setattr(agent_services, "run_agent", lambda _id, deps: {"done": True})
    return record


@override_settings(LLM_RATE_LIMIT_WAIT_SECONDS=300)
def test_a_run_paid_by_an_nvidia_key_uses_the_chat_client(built: dict[str, Any]) -> None:
    inv: Investigation = InvestigationFactory(repository=RepositoryFactory(), status=S.PENDING)
    org = inv.repository.organization
    services.store_key(
        actor=org.owner,
        scope=KeyScope.ORGANIZATION,
        organization=org,
        api_key=NV_KEY,
        provider=Provider.NVIDIA,
        model=NEMOTRON,
    )
    agent_services.execute_investigation(inv.pk)
    assert built["kind"] == "chat"
    assert built["base_url"] == "https://integrate.api.nvidia.com/v1"
    assert built["model"] == NEMOTRON
    assert built["provider_name"] == "NVIDIA"
    assert built["key_label"] == "the organization's NVIDIA key"
    assert built["rate_limit_wait_budget"] == 300
