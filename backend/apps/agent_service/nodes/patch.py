from typing import Any

from django.conf import settings

from apps.agent_service.state import AgentState
from apps.investigations.models import InvestigationStatus as S
from apps.investigations.models import ProposedFix, ValidationStatus
from apps.investigations.status import max_patch_attempts

from ..patching import PatchCheck, check_patch, normalize_patch, trim_eof_context
from ..prompts import render, untrusted
from ..redact import redact
from ..schemas import PatchProposal
from .base import MAX_CONTEXT_CHARS, NodeContext, as_json, file_block, read_excerpt, system_prompt

READY_REASON = "Patch ready; awaiting sandbox validation (Phase 3)."


def generate_patch(state: AgentState, ctx: NodeContext) -> dict[str, Any]:
    ctx.advance(S.GENERATING_PATCH)
    inv = ctx.investigation
    attempt = inv.retry_count + 1
    workspace = ctx.workspace()
    root = state.get("root_cause", {})
    affected: list[str] = list(root.get("affected_files", []))

    blocks: list[str] = []
    total = 0
    context_files = state.get("repository_context", {}).get("files", {})
    for path in [*affected, *context_files]:
        content = (
            read_excerpt(workspace, path, max_chars=60_000)
            if path in affected
            else context_files.get(path)
        )
        if content is None or total + len(content) > MAX_CONTEXT_CHARS * 2:
            continue
        blocks.append(file_block(path, content))
        total += len(content)

    feedback = state.get("patch_feedback", "")
    user = render(
        "generate_patch_user",
        root_cause=as_json(root),
        feedback=untrusted("previous_attempt", feedback) if feedback else "",
        files="\n\n".join(dict.fromkeys(blocks)) or "(no files)",
    )
    result = ctx.deps.llm.structured(
        system=system_prompt("generate_patch"), user=user, schema=PatchProposal, effort="high"
    )
    ctx.track(result)
    proposal = result.value
    patch_text = normalize_patch(proposal.patch) if proposal.patch.strip() else proposal.patch
    if patch_text.strip():
        patch_text = trim_eof_context(workspace, patch_text)

    if redact(patch_text) != patch_text:
        check = PatchCheck(False, "patch contains what looks like a credential")
    else:
        check = check_patch(
            workspace,
            patch_text,
            max_files=5,
            max_lines=200,
            allow_ci=any(p.startswith(".github/") for p in affected),
            allow_workflows=settings.BUILDFIX_ALLOW_WORKFLOW_CHANGES,
        )
    if check.ok:
        status = ValidationStatus.PENDING
    elif check.reason.startswith("patch does not apply"):
        status = ValidationStatus.PATCH_FAILED
    else:
        status = ValidationStatus.REJECTED

    ProposedFix.objects.update_or_create(
        investigation=inv,
        run_number=inv.run_number,
        attempt_number=attempt,
        defaults={
            "patch": redact(patch_text),
            "explanation": proposal.explanation,
            "files_changed": check.files or proposal.files_changed,
            "validation_status": status,
            "validation_output": redact(check.reason),
        },
    )
    ctx.summary = f"attempt {attempt}: {'applies cleanly' if check.ok else check.reason[:200]}"

    update: dict[str, Any] = {
        "proposed_patch": patch_text,
        "patch_ok": check.ok,
        "validation_status": status,
        "validation_output": check.reason,
        "retry_count": inv.retry_count,
    }
    if check.ok:
        update["patch_feedback"] = ""
        if ctx.deps.sandbox is None:  # no sandbox configured: stop at "patch ready"
            update["final_status"] = S.VALIDATING
            update["status_reason"] = READY_REASON
    elif attempt >= max_patch_attempts():
        update["final_status"] = S.UNABLE_TO_FIX
        update["status_reason"] = (
            f"All {max_patch_attempts()} patch attempts were rejected or did not apply. "
            f"Last problem: {check.reason}"
        )[:500]
    else:
        update["patch_feedback"] = (
            f"Your previous patch (attempt {attempt}) was not usable: {check.reason}\n\n"
            f"Previous patch:\n{patch_text[:8000]}"
        )
    return update


def retry_patch(state: AgentState, ctx: NodeContext) -> dict[str, Any]:
    reason = str(state.get("validation_output", ""))
    ctx.advance(S.RETRYING, reason=f"Retrying: {reason}"[:500])
    ctx.summary = f"retry {ctx.investigation.retry_count} after: {reason[:150]}"
    return {"retry_count": ctx.investigation.retry_count}
