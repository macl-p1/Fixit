"""Entry point that runs (or resumes) the agent for one investigation."""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from typing import Any

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver

from apps.investigations.models import Investigation
from apps.investigations.models import InvestigationStatus as S
from apps.investigations.status import FINAL_STATUSES

from .graph import build_graph
from .nodes.base import AgentDeps
from .state import AgentState

__all__ = ["AgentDeps", "default_deps", "run_agent"]

# Phase 2 stops at "validating" (patch ready); treat it as done until the sandbox exists.
DONE_STATUSES = {*FINAL_STATUSES, S.VALIDATING}


def default_deps() -> AgentDeps:
    from apps.github_integration.factory import get_github_client

    from .llm.openai_client import OpenAIClient

    if not settings.OPENAI_API_KEY:
        raise ImproperlyConfigured("Set OPENAI_API_KEY to run the agent")
    llm = OpenAIClient(api_key=settings.OPENAI_API_KEY, model=settings.BUILDFIX_LLM_MODEL)
    return AgentDeps(llm=llm, github=get_github_client())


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
        yield InMemorySaver()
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
    investigation = Investigation.objects.select_related("repository__installation").get(
        pk=investigation_id
    )
    if investigation.status in DONE_STATUSES:
        return {"skipped": True, "status": investigation.status}

    deps = deps or default_deps()
    config: RunnableConfig = {
        "configurable": {"thread_id": f"investigation-{investigation_id}"},
        "recursion_limit": 40,
    }
    saver_cm = (
        nullcontext(checkpointer) if checkpointer is not None else checkpointer_for_settings()
    )
    with saver_cm as saver:
        graph = build_graph(deps, saver, interrupt_after=interrupt_after)
        snapshot = graph.get_state(config)
        if snapshot.next:
            result = graph.invoke(None, config)
        else:
            result = graph.invoke(initial_state(investigation), config)
    return dict(result)
