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
from langgraph.types import Command

from apps.investigations.models import Investigation, ProposedFix, ValidationStatus
from apps.investigations.models import InvestigationStatus as S
from apps.investigations.status import FINAL_STATUSES

from .graph import build_graph
from .nodes.base import AgentDeps
from .state import AgentState

__all__ = ["AgentDeps", "default_deps", "run_agent"]

# One in-memory saver per process when AGENT_CHECKPOINTER=memory (tests, eval), so a paused
# graph can be resumed later in the same process. Production uses PostgresSaver.
_MEMORY_SAVER = InMemorySaver()


def reset_memory_checkpoints() -> None:
    global _MEMORY_SAVER
    _MEMORY_SAVER = InMemorySaver()


def thread_id(investigation: Investigation) -> str:
    return f"investigation-{investigation.pk}-run-{investigation.run_number}"


def is_validated(investigation: Investigation) -> bool:
    return ProposedFix.objects.filter(
        investigation=investigation,
        run_number=investigation.run_number,
        validation_status=ValidationStatus.PASSED,
    ).exists()


def default_deps() -> AgentDeps:
    from apps.github_integration.factory import get_github_client

    from .llm.openai_client import OpenAIClient

    if not settings.OPENAI_API_KEY:
        raise ImproperlyConfigured("Set OPENAI_API_KEY to run the agent")
    from .sandbox_dispatch import CelerySandbox

    llm = OpenAIClient(api_key=settings.OPENAI_API_KEY, model=settings.BUILDFIX_LLM_MODEL)
    return AgentDeps(llm=llm, github=get_github_client(), sandbox=CelerySandbox())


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
    if investigation.status in FINAL_STATUSES or (
        investigation.status == S.VALIDATING and is_validated(investigation)
    ):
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
