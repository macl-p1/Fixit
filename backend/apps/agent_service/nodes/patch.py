from typing import Any

from django.conf import settings

from apps.agent_service.state import AgentState
from apps.investigations.models import InvestigationStatus as S
from apps.investigations.models import ProposedFix, ValidationStatus
from apps.investigations.status import max_patch_attempts

from ..edits import EditError, edits_to_patch
from ..llm.base import LLMOutputLimit
from ..patching import PatchCheck, check_patch, is_test_path, normalize_patch, trim_eof_context
from ..prompts import render, untrusted
from ..redact import redact, redact_code
from ..schemas import PatchProposal
from .base import MAX_CONTEXT_CHARS, NodeContext, as_json, file_block, read_excerpt, system_prompt
from .root_cause import _reproduction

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

    feedback = previous_attempts(
        list(state.get("feedback_history", [])), state.get("patch_feedback", "")
    )
    # Once a workflow/conftest change was refused in this run, every later attempt is reminded,
    # also after a sandbox failure (field test S7).
    if feedback and state.get("environment_refused") and ENVIRONMENT_GUIDANCE not in feedback:
        feedback = ENVIRONMENT_GUIDANCE + feedback
    user = render(
        "generate_patch_user",
        root_cause=as_json(root),
        feedback=untrusted("previous_attempts", feedback) if feedback else "",
        reproduction=_reproduction(state),
        files="\n\n".join(dict.fromkeys(blocks)) or "(no files)",
    )
    try:
        result = ctx.deps.reasoning_llm.structured(
            system=system_prompt("generate_patch"), user=user, schema=PatchProposal, effort="high"
        )
    except LLMOutputLimit as exc:
        # High effort spent the output budget on reasoning: try once more, thinking less.
        if exc.usage is not None:
            ctx.usage = ctx.usage.add(exc.usage)
        result = ctx.deps.reasoning_llm.structured(
            system=system_prompt("generate_patch"), user=user, schema=PatchProposal, effort="medium"
        )
    ctx.track(result)
    proposal = result.value
    edit_error = ""
    if proposal.edits:
        # BuildFix builds the diff from find/replace edits (field test 2026-12-22).
        try:
            patch_text = edits_to_patch(workspace, proposal.edits)
        except EditError as exc:
            patch_text, edit_error = "", str(exc)
    else:
        patch_text = normalize_patch(proposal.patch) if proposal.patch.strip() else proposal.patch
        if patch_text.strip():
            patch_text = trim_eof_context(workspace, patch_text)

    if edit_error:
        check = PatchCheck(False, f"patch does not apply: {edit_error}")
    elif redact_code(patch_text) != patch_text:  # a patch is code: quoted secrets only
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
    if check.ok and not settings.BUILDFIX_ALLOW_TEST_ONLY_FIXES:
        refusal = _test_only_refusal(check.files, root)
        if refusal:
            check = PatchCheck(False, refusal, files=check.files)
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
            "patch": redact_code(patch_text),
            "explanation": proposal.explanation,
            "files_changed": check.files or proposal.files_changed,
            "validation_status": status,
            "validation_output": redact(check.reason),
        },
    )
    ctx.summary = f"attempt {attempt}: {'applies cleanly' if check.ok else check.reason[:200]}"

    update: dict[str, Any] = {
        "environment_refused": bool(state.get("environment_refused"))
        or (not check.ok and _environment_refusal(check.reason)),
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
        guidance = ENVIRONMENT_GUIDANCE if _environment_refusal(check.reason) else ""
        update["patch_feedback"] = (
            f"Your previous patch (attempt {attempt}) was not usable: {check.reason}\n\n"
            f"{guidance}Previous patch:\n{patch_text[:8000]}"
        )
        update["feedback_history"] = [
            *state.get("feedback_history", []),
            update["patch_feedback"],
        ]
    return update


MAX_FEEDBACK_ENTRY_CHARS = 8_000
MAX_FEEDBACK_CHARS = 24_000


def previous_attempts(history: list[str], latest: str) -> str:
    """Every earlier attempt's problem and log, oldest first, for the next attempt (owner's
    decision, 2026-12-22). Each entry is capped; if they don't all fit, the oldest go first."""
    entries = [e for e in history if e] or ([latest] if latest else [])
    capped = [
        e if len(e) <= MAX_FEEDBACK_ENTRY_CHARS else e[:MAX_FEEDBACK_ENTRY_CHARS] for e in entries
    ]
    while len(capped) > 1 and sum(len(e) for e in capped) > MAX_FEEDBACK_CHARS:
        capped.pop(0)
    return "\n\n----- next attempt -----\n\n".join(capped)


ENVIRONMENT_GUIDANCE = (
    "BuildFix never changes CI workflows or conftest.py. Leave failures that need an "
    "environment change (a CI variable, a service, a setting) as they are: fix only what the "
    "code can fix, and say in the explanation what the environment needs. Those tests will be "
    "reported as still failing.\n\n"
)


def _environment_refusal(reason: str) -> bool:
    return any(
        marker in reason
        for marker in ("workflow files are not allowed", "conftest.py", "CI configuration")
    )


def _test_only_refusal(files: list[str], root: dict[str, Any]) -> str:
    """Item 4 (2026-12-22): a patch whose every file is a test, and which edits a failing test
    itself, makes CI green by agreeing with the code; refused unless
    BUILDFIX_ALLOW_TEST_ONLY_FIXES is on."""
    targets = {str(t).split("::", 1)[0] for t in root.get("target_tests", [])}
    if not files or not all(is_test_path(f) for f in files) or not (set(files) & targets):
        return ""
    return (
        "the patch only changes the failing test, so it makes CI pass by agreeing with the code. "
        "Fix the code under test instead. If you're sure the test itself is outdated, say why in "
        "the explanation and change the code that the test describes, not just the assertion"
    )


def retry_patch(state: AgentState, ctx: NodeContext) -> dict[str, Any]:
    reason = str(state.get("validation_output", ""))
    ctx.advance(S.RETRYING, reason=f"Retrying: {reason}"[:500])
    ctx.summary = f"retry {ctx.investigation.retry_count} after: {reason[:150]}"
    return {"retry_count": ctx.investigation.retry_count}
