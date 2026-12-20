from typing import Any

from apps.agent_service.state import AgentState
from apps.investigations.models import InvestigationStatus as S

from ..prompts import render, untrusted
from ..schemas import ErrorAnalysis
from .base import NodeContext, system_prompt


def analyze_logs(state: AgentState, ctx: NodeContext) -> dict[str, Any]:
    ctx.advance(S.ANALYZING)
    parsed = state.get("parsed_log", {})
    inv = ctx.investigation
    user = render(
        "analyze_logs_user",
        repo=state["repo_full_name"],
        workflow=inv.workflow_name,
        branch=inv.branch,
        sha=state["commit_sha"][:12],
        failed_step=str(parsed.get("failed_step") or "unknown"),
        command=str(parsed.get("command") or "unknown"),
        files=", ".join(parsed.get("file_paths", [])[:20]) or "none",
        tests=", ".join(parsed.get("failing_tests", [])[:20]) or "none",
        log=untrusted("ci_log", state["logs"]),
    )
    result = ctx.deps.llm.structured(
        system=system_prompt("analyze_logs"), user=user, schema=ErrorAnalysis, effort="low"
    )
    ctx.track(result)
    analysis = result.value
    ctx.summary = f"error_type={analysis.error_type}; code_problem={analysis.is_code_problem}"
    update: dict[str, Any] = {"error_analysis": analysis.model_dump()}
    if not analysis.is_code_problem:
        inv.error_type = analysis.error_type[:100]
        inv.root_cause = analysis.summary
        inv.explanation = analysis.summary
        inv.save(update_fields=["error_type", "root_cause", "explanation"])
        update["final_status"] = S.UNABLE_TO_FIX
        update["status_reason"] = f"The failure is not a code problem: {analysis.summary}"[:500]
    return update
