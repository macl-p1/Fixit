"""LangGraph wiring (SPEC §4.1). Every node is wrapped so it records an AgentExecution and
turns exceptions into a recorded, final outcome instead of a crash."""

import logging
import time
from collections.abc import Callable, Sequence
from itertools import pairwise
from typing import Any

from django.utils import timezone
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.errors import GraphBubbleUp
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from apps.github_integration.client import GitHubError
from apps.investigations.models import (
    AgentExecution,
    ExecutionStatus,
    Investigation,
)
from apps.investigations.models import InvestigationStatus as S

from .llm.base import LLMError, LLMRefusal
from .nodes.analyze import analyze_logs
from .nodes.base import AgentDeps, NodeContext
from .nodes.context import retrieve_repository_context
from .nodes.fetch_logs import fetch_failure_logs
from .nodes.finalize import finalize_investigation
from .nodes.patch import generate_patch, retry_patch
from .nodes.pull_request import create_pull_request
from .nodes.root_cause import identify_root_cause
from .nodes.validate import apply_patch, evaluate_validation, reproduce_failure, validate_patch
from .redact import redact
from .retry_policy import is_transient
from .state import AgentState
from .workspace import WorkspaceError

logger = logging.getLogger(__name__)

NodeFn = Callable[[AgentState, NodeContext], dict[str, Any]]
_EXPLAINABLE = (GitHubError, LLMError, WorkspaceError)


def _safe_reason(node: str, exc: Exception) -> str:
    detail = str(exc) if isinstance(exc, _EXPLAINABLE) else type(exc).__name__
    return redact(f"{node} failed: {detail}")[:500]


def _input_summary(state: AgentState) -> str:
    keys = [
        k
        for k in ("logs", "error_analysis", "repository_context", "root_cause", "patch_feedback")
        if state.get(k)
    ]
    return f"attempt {state.get('retry_count', 0) + 1}; has {', '.join(keys) or 'identity only'}"


def recorded(name: str, fn: NodeFn, deps: AgentDeps) -> Callable[[AgentState], dict[str, Any]]:
    def node(state: AgentState) -> dict[str, Any]:
        investigation = Investigation.objects.get(pk=state["investigation_id"])
        execution = AgentExecution.objects.create(
            investigation=investigation,
            node_name=name,
            attempt_number=investigation.retry_count + 1,
            input_summary=_input_summary(state),
        )
        ctx = NodeContext(deps=deps, investigation=investigation, state=dict(state))  # type: ignore[arg-type]
        started = time.monotonic()
        try:
            update = fn(state, ctx)
            execution.status = ExecutionStatus.SUCCEEDED
        except GraphBubbleUp:  # LangGraph pause (interrupt): record it, then let it through
            execution.status = ExecutionStatus.SUCCEEDED
            execution.output_summary = redact(ctx.summary or "paused")[:2000]
            execution.finished_at = timezone.now()
            execution.duration_ms = int((time.monotonic() - started) * 1000)
            execution.save()
            raise
        except LLMRefusal as exc:
            execution.status, execution.error = ExecutionStatus.FAILED, redact(str(exc))[:2000]
            update = {
                "final_status": S.UNABLE_TO_FIX,
                "status_reason": f"The model declined to continue at {name}.",
            }
        except Exception as exc:
            if isinstance(exc, LLMError) and exc.usage is not None:
                ctx.usage = ctx.usage.add(exc.usage)  # what the failed call cost
            logger.exception("agent node %s failed for investigation %s", name, investigation.pk)
            execution.status = ExecutionStatus.FAILED
            execution.error = redact(f"{type(exc).__name__}: {exc}")[:2000]
            update = {
                "final_status": S.FAILED,
                "status_reason": _safe_reason(name, exc),
                "retryable": is_transient(exc),
            }
        if ctx.state.get("workspace_path") and ctx.state.get("workspace_path") != state.get(
            "workspace_path"
        ):
            update.setdefault("workspace_path", ctx.state["workspace_path"])
        execution.output_summary = redact(ctx.summary)[:2000]
        execution.token_usage = ctx.usage.as_dict()
        execution.finished_at = timezone.now()
        execution.duration_ms = int((time.monotonic() - started) * 1000)
        execution.save()
        return update

    return node


def _next(default: str) -> Callable[[AgentState], str]:
    def route(state: AgentState) -> str:
        return "finalize_investigation" if state.get("final_status") else default

    return route


def _after_patch(state: AgentState) -> str:
    if state.get("final_status"):
        return "finalize_investigation"
    return "apply_patch" if state.get("patch_ok") else "retry_patch"


def _after_apply(state: AgentState) -> str:
    if state.get("final_status"):
        return "finalize_investigation"
    return "validate_patch" if state.get("sandbox_archives") else "retry_patch"


def _after_evaluate(state: AgentState) -> str:
    if state.get("final_status"):
        return "finalize_investigation"
    return "create_pull_request" if state.get("validated") else "retry_patch"


def build_graph(
    deps: AgentDeps,
    checkpointer: BaseCheckpointSaver[Any] | None,
    *,
    interrupt_after: Sequence[str] | None = None,
) -> CompiledStateGraph[Any, Any, Any, Any]:
    graph = StateGraph(AgentState)
    steps: list[tuple[str, NodeFn]] = [
        ("fetch_failure_logs", fetch_failure_logs),
        ("analyze_logs", analyze_logs),
        ("retrieve_repository_context", retrieve_repository_context),
        ("reproduce_failure", reproduce_failure),
        ("identify_root_cause", identify_root_cause),
        ("generate_patch", generate_patch),
        ("apply_patch", apply_patch),
        ("validate_patch", validate_patch),
        ("evaluate_validation", evaluate_validation),
        ("retry_patch", retry_patch),
        ("create_pull_request", create_pull_request),
        ("finalize_investigation", finalize_investigation),
    ]
    for name, fn in steps:
        graph.add_node(name, recorded(name, fn, deps))  # type: ignore[call-overload]

    graph.add_edge(START, "fetch_failure_logs")
    order = [
        "fetch_failure_logs",
        "analyze_logs",
        "retrieve_repository_context",
        "reproduce_failure",
        "identify_root_cause",
        "generate_patch",
    ]
    for current, following in pairwise(order):
        graph.add_conditional_edges(
            current, _next(following), [following, "finalize_investigation"]
        )
    graph.add_conditional_edges(
        "generate_patch", _after_patch, ["apply_patch", "retry_patch", "finalize_investigation"]
    )
    graph.add_conditional_edges(
        "apply_patch", _after_apply, ["validate_patch", "retry_patch", "finalize_investigation"]
    )
    graph.add_conditional_edges(
        "validate_patch",
        _next("evaluate_validation"),
        ["evaluate_validation", "finalize_investigation"],
    )
    graph.add_conditional_edges(
        "evaluate_validation",
        _after_evaluate,
        ["create_pull_request", "retry_patch", "finalize_investigation"],
    )
    graph.add_edge("create_pull_request", "finalize_investigation")
    graph.add_conditional_edges(
        "retry_patch", _next("generate_patch"), ["generate_patch", "finalize_investigation"]
    )
    graph.add_edge("finalize_investigation", END)
    return graph.compile(checkpointer=checkpointer, interrupt_after=list(interrupt_after or []))
