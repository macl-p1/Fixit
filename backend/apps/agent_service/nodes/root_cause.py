from typing import Any

from django.conf import settings

from apps.agent_service.state import AgentState
from apps.investigations.models import InvestigationStatus as S

from ..prompts import render, untrusted
from ..schemas import RootCause
from .base import NodeContext, as_json, file_block, system_prompt


def _reproduction(state: AgentState) -> str:
    text = state.get("reproduction", "")
    if not text:
        return ""
    return "The failing check, run in BuildFix's sandbox before any change:\n" + untrusted(
        "sandbox_run", text
    )


def identify_root_cause(state: AgentState, ctx: NodeContext) -> dict[str, Any]:
    context = state.get("repository_context", {})
    files = "\n\n".join(file_block(p, c) for p, c in context.get("files", {}).items())
    user = render(
        "identify_root_cause_user",
        analysis=as_json(state.get("error_analysis", {})),
        notes=str(context.get("notes", "")),
        ci_tests=untrusted(
            "ci_failing_tests", "\n".join(state.get("parsed_log", {}).get("failing_tests", []))
        )
        if state.get("parsed_log", {}).get("failing_tests")
        else "(none reported)",
        log=untrusted("ci_log", state["logs"]),
        reproduction=_reproduction(state),
        files=files or "(no files)",
    )
    result = ctx.deps.reasoning_llm.structured(
        system=system_prompt("identify_root_cause"),
        user=user,
        schema=RootCause,
        effort=settings.BUILDFIX_LLM_REASONING_EFFORT,
    )
    ctx.track(result)
    root = result.value
    confidence = min(1.0, max(0.0, root.confidence))

    inv = ctx.investigation
    inv.error_type = root.error_type[:100]
    inv.root_cause = root.root_cause
    inv.affected_files = root.affected_files
    inv.explanation = root.explanation
    inv.confidence = confidence
    inv.save(
        update_fields=["error_type", "root_cause", "affected_files", "explanation", "confidence"]
    )

    ctx.summary = (
        f"{root.error_type}; confidence {confidence:.2f}; files {root.affected_files}; "
        f"targets {root.target_tests[:5]}"
    )
    update: dict[str, Any] = {"root_cause": root.model_dump(), "confidence": confidence}
    threshold = float(settings.BUILDFIX_MIN_CONFIDENCE)
    if not root.affected_files:
        update["final_status"] = S.UNABLE_TO_FIX
        update["status_reason"] = (
            "The diagnosis names no affected files, so there is nothing to patch."
        )
    elif confidence < threshold:
        update["final_status"] = S.UNABLE_TO_FIX
        update["status_reason"] = (
            f"Diagnosis confidence {confidence:.2f} is below the {threshold:.2f} threshold; "
            "not generating a fix without enough evidence."
        )
    return update
