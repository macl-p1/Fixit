"""Entry point that runs (or resumes) the agent for one investigation."""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from functools import partial
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from apps.investigations.models import Investigation
from apps.investigations.status import FINAL_STATUSES

from .graph import build_graph
from .nodes.base import AgentDeps
from .state import AgentState

if TYPE_CHECKING:
    from apps.llm_keys.services import ResolvedKey

__all__ = ["AgentDeps", "default_deps", "run_agent"]

# One in-memory saver per process when AGENT_CHECKPOINTER=memory (tests, eval), so a paused
# graph can be resumed later in the same process. Production uses PostgresSaver.
_MEMORY_SAVER = InMemorySaver()


def reset_memory_checkpoints() -> None:
    global _MEMORY_SAVER
    _MEMORY_SAVER = InMemorySaver()


def thread_id(investigation: Investigation) -> str:
    return f"investigation-{investigation.pk}-run-{investigation.run_number}"


def default_deps(key: "ResolvedKey | None" = None) -> AgentDeps:
    """Real dependencies. ``key`` is the OpenAI key chosen for this run (apps.llm_keys);
    without one, BuildFix's own key. The key lives only in the client, never in state."""
    from apps.github_integration.factory import get_github_client
    from apps.llm_keys.services import record_failure

    from .llm import chat_client, openai_client
    from .sandbox_dispatch import RunnerSandbox

    api_key = key.api_key if key is not None else settings.OPENAI_API_KEY
    if not api_key:
        raise ImproperlyConfigured("Set OPENAI_API_KEY to run the agent")
    user_key = key is not None and key.row_id is not None
    provider = key.provider if key is not None else "openai"
    base_url = {
        "openrouter": settings.OPENROUTER_BASE_URL,
        "nvidia": settings.NVIDIA_BASE_URL,
    }.get(provider)
    # NVIDIA's hosted API has no Responses API: its runs use the Chat Completions client.
    client_cls = (
        chat_client.ChatCompletionsClient if provider == "nvidia" else openai_client.OpenAIClient
    )
    base_model = key.model if key is not None and key.model else settings.BUILDFIX_LLM_MODEL
    if key is not None and key.row_id is not None:
        strong_model = key.strong_model
    else:
        strong_model = settings.BUILDFIX_LLM_STRONG_MODEL if provider == "openai" else ""

    def build(model: str) -> Any:
        return client_cls(
            api_key=api_key,
            model=model,
            base_url=base_url,
            provider_name={"openrouter": "OpenRouter", "nvidia": "NVIDIA"}.get(provider),
            max_output_tokens=settings.BUILDFIX_LLM_MAX_OUTPUT_TOKENS,
            rate_limit_wait_budget=settings.LLM_RATE_LIMIT_WAIT_SECONDS if base_url else 0,
            key_label=key.label if user_key and key is not None else None,
            on_key_error=(
                partial(record_failure, key.row_id)
                if key is not None and key.row_id is not None
                else None
            ),
        )

    llm = build(base_model)
    # Per-step models: a stronger model for root cause and patch, when one is named.
    strong = build(strong_model) if strong_model and strong_model != base_model else None
    return AgentDeps(
        llm=llm, github=get_github_client(), sandbox=RunnerSandbox(), strong_llm=strong
    )


def _postgres_conninfo() -> str:
    from psycopg.conninfo import make_conninfo

    db = connection.settings_dict  # the live settings (test DB name during tests)
    return make_conninfo(
        dbname=db.get("NAME") or "",
        user=db.get("USER") or "",
        password=db.get("PASSWORD") or "",
        host=db.get("HOST") or "",
        port=str(db.get("PORT") or ""),
    )


@contextmanager
def checkpointer_for_settings() -> Iterator[BaseCheckpointSaver[Any]]:
    if settings.AGENT_CHECKPOINTER == "memory" or connection.vendor != "postgresql":
        yield _MEMORY_SAVER
        return
    from langgraph.checkpoint.postgres import PostgresSaver

    with PostgresSaver.from_conn_string(_postgres_conninfo()) as saver:
        saver.setup()  # idempotent: creates checkpoint tables on first use
        yield saver


def initial_state(investigation: Investigation) -> AgentState:
    repo = investigation.repository
    return {
        "investigation_id": investigation.pk,
        "repository_id": repo.pk,
        "workflow_run_id": investigation.workflow_run_id,
        "repo_full_name": repo.full_name,
        "installation_id": repo.installation.installation_id,
        "commit_sha": investigation.commit_sha,
        "retry_count": investigation.retry_count,
    }


def run_agent(
    investigation_id: int,
    *,
    deps: AgentDeps | None = None,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    interrupt_after: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Start, resume or skip the agent for one investigation.

    Skips finished work; resumes a paused graph (waiting for the sandbox) or an interrupted
    one from its checkpoint; otherwise starts a fresh run for the current ``run_number``.
    """
    investigation = Investigation.objects.select_related("repository__installation").get(
        pk=investigation_id
    )
    if investigation.status in FINAL_STATUSES:
        return {"skipped": True, "status": investigation.status}

    deps = deps or default_deps()
    config: RunnableConfig = {
        "configurable": {"thread_id": thread_id(investigation)},
        "recursion_limit": 60,
    }
    saver_cm = (
        nullcontext(checkpointer) if checkpointer is not None else checkpointer_for_settings()
    )
    with saver_cm as saver:
        graph = build_graph(deps, saver, interrupt_after=interrupt_after)
        snapshot = graph.get_state(config)
        if snapshot.next:
            command: Any = Command(resume="sandbox") if snapshot.interrupts else None
            result = graph.invoke(command, config)
        elif snapshot.values:
            return {"skipped": True, "status": investigation.status}  # this run already finished
        else:
            result = graph.invoke(initial_state(investigation), config)
    return dict(result)
