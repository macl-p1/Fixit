"""Phase 3 validation nodes: apply_patch → validate_patch (pause for the sandbox) →
evaluate_validation (SPEC §3.6, §4.1)."""

import shutil
import tempfile
from pathlib import Path
from typing import Any

from django.conf import settings
from langgraph.types import interrupt

from apps.agent_service.state import AgentState
from apps.investigations.models import InvestigationStatus as S
from apps.investigations.models import ProposedFix, ValidationStatus
from apps.investigations.status import max_patch_attempts
from apps.sandbox_service.commands import check_command
from apps.sandbox_service.install import install_commands
from apps.sandbox_service.models import RunKind, RunStatus, SandboxRun
from apps.sandbox_service.services import write_archive

from ..patching import git_apply
from ..redact import redact
from .base import NodeContext

VALIDATED_REASON = "Validated: the check passes in the sandbox. PR creation arrives in Phase 4."
NOT_REPRODUCIBLE = (
    "The failing check passed in the sandbox without any change, so the failure couldn't be "
    "reproduced there (it may depend on the CI environment). Not proposing an unvalidated fix."
)
FEEDBACK_CHARS = 6000


def _attempt(ctx: NodeContext) -> int:
    return ctx.investigation.retry_count + 1


def _fix(ctx: NodeContext) -> ProposedFix:
    inv = ctx.investigation
    return ProposedFix.objects.get(
        investigation=inv, run_number=inv.run_number, attempt_number=_attempt(ctx)
    )


def _retry_or_give_up(ctx: NodeContext, problem: str, feedback: str) -> dict[str, Any]:
    if _attempt(ctx) >= max_patch_attempts():
        return {
            "final_status": S.UNABLE_TO_FIX,
            "status_reason": (
                f"All {max_patch_attempts()} patch attempts failed validation. "
                f"Last problem: {problem}"
            )[:500],
        }
    return {"validation_output": problem, "patch_feedback": feedback}


def apply_patch(state: AgentState, ctx: NodeContext) -> dict[str, Any]:
    ctx.advance(S.VALIDATING)
    inv = ctx.investigation
    attempt = _attempt(ctx)
    pristine = ctx.workspace()
    base = Path(settings.AGENT_WORKSPACE_DIR) if settings.AGENT_WORKSPACE_DIR else None
    copy_root = Path(tempfile.mkdtemp(prefix=f"buildfix-{inv.pk}-attempt-{attempt}-", dir=base))
    try:
        work = copy_root / "repo"
        shutil.copytree(pristine.root, work, symlinks=False)
        applied = git_apply(work, state["proposed_patch"])
        if not applied.ok:
            fix = _fix(ctx)
            fix.validation_status = ValidationStatus.PATCH_FAILED
            fix.validation_output = redact(applied.reason)
            fix.save(update_fields=["validation_status", "validation_output"])
            ctx.summary = f"attempt {attempt}: {applied.reason[:150]}"
            return {"sandbox_archives": {}} | _retry_or_give_up(
                ctx,
                applied.reason,
                f"Your previous patch (attempt {attempt}) did not apply: {applied.reason}",
            )
        archives = {
            "patched": write_archive(
                work, investigation_id=inv.pk, run_number=inv.run_number, label=f"attempt-{attempt}"
            ),
        }
        installs = {"patched": install_commands(work)}
        if attempt == 1:
            archives["baseline"] = write_archive(
                pristine.root, investigation_id=inv.pk, run_number=inv.run_number, label="baseline"
            )
            installs["baseline"] = install_commands(pristine.root)
    finally:
        shutil.rmtree(copy_root, ignore_errors=True)

    command = check_command(state.get("parsed_log", {}).get("command"))
    ctx.summary = f"attempt {attempt} applied; check {' '.join(command)}"
    return {
        "sandbox_archives": archives,
        "check_command": command,
        "sandbox_installs": installs,
    }


def _runs(ctx: NodeContext) -> dict[str, SandboxRun]:
    inv = ctx.investigation
    return {
        r.kind: r
        for r in SandboxRun.objects.filter(
            investigation=inv, run_number=inv.run_number, attempt_number=_attempt(ctx)
        )
    }


def validate_patch(state: AgentState, ctx: NodeContext) -> dict[str, Any]:
    inv = ctx.investigation
    attempt = _attempt(ctx)
    needed = [RunKind.PATCHED] + ([RunKind.BASELINE] if attempt == 1 else [])
    archives = state.get("sandbox_archives", {})
    installs = state.get("sandbox_installs", {})
    fix = _fix(ctx)
    created = False
    for kind in needed:
        _, was_created = SandboxRun.objects.get_or_create(
            investigation=inv,
            run_number=inv.run_number,
            attempt_number=attempt,
            kind=kind,
            defaults={
                "proposed_fix": fix if kind == RunKind.PATCHED else None,
                "archive": archives.get(kind, ""),
                "check_command": state.get("check_command", []),
                "install_commands": installs.get(kind, []),
            },
        )
        created = created or was_created
    if created:
        ctx.deps.sandbox.submit(inv.pk, inv.run_number, attempt)

    runs = _runs(ctx)
    while not all(runs.get(k) and runs[k].is_done for k in needed):
        ctx.summary = f"attempt {attempt}: waiting for the sandbox"
        interrupt({"waiting_for": "sandbox", "investigation": inv.pk, "attempt": attempt})
        runs = _runs(ctx)  # resumed: the sandbox worker has (probably) finished
    ctx.summary = f"attempt {attempt}: sandbox results received"
    return {"sandbox_runs": {kind: run.pk for kind, run in runs.items()}}


def evaluate_validation(state: AgentState, ctx: NodeContext) -> dict[str, Any]:
    attempt = _attempt(ctx)
    runs = _runs(ctx)
    fix = _fix(ctx)
    baseline = runs.get(RunKind.BASELINE)
    patched = runs[RunKind.PATCHED]

    for run in (baseline, patched):
        if run is not None and run.status == RunStatus.ERROR:
            ctx.summary = f"sandbox error: {run.error[:150]}"
            return {"final_status": S.FAILED, "status_reason": f"Sandbox error: {run.error}"[:500]}

    if baseline is not None:
        if not baseline.install_ok:
            fix.validation_status = ValidationStatus.FAILED
            fix.validation_output = baseline.output_tail
            fix.save(update_fields=["validation_status", "validation_output"])
            ctx.summary = "baseline: dependencies could not be installed"
            return {
                "final_status": S.UNABLE_TO_FIX,
                "status_reason": (
                    "The repository's dependencies could not be installed in the sandbox."
                ),
            }
        if baseline.exit_code == 0 and not baseline.timed_out:
            fix.validation_status = ValidationStatus.FAILED
            fix.validation_output = (
                "Not validated: the check already passes without the patch.\n\n"
                + baseline.output_tail
            )
            fix.save(update_fields=["validation_status", "validation_output"])
            ctx.summary = "baseline passed: not reproducible"
            return {"final_status": S.UNABLE_TO_FIX, "status_reason": NOT_REPRODUCIBLE}

    fix.exit_code = patched.exit_code
    fix.validation_output = patched.output_tail
    if patched.install_ok and patched.exit_code == 0 and not patched.timed_out:
        fix.validation_status = ValidationStatus.PASSED
        fix.save(update_fields=["validation_status", "validation_output", "exit_code"])
        ctx.summary = f"attempt {attempt}: passed ({patched.junit or 'no junit'})"
        return {"final_status": S.VALIDATING, "status_reason": VALIDATED_REASON}

    fix.validation_status = ValidationStatus.FAILED
    fix.save(update_fields=["validation_status", "validation_output", "exit_code"])
    if not patched.install_ok:
        problem = "dependencies could not be installed with the patch applied"
    elif patched.timed_out:
        problem = "the check timed out in the sandbox"
    else:
        problem = f"the check still fails in the sandbox (exit {patched.exit_code})"
    ctx.summary = f"attempt {attempt}: {problem}"
    tail = patched.output_tail[-FEEDBACK_CHARS:]
    return _retry_or_give_up(
        ctx,
        problem,
        f"Your previous patch (attempt {attempt}) applied, but {problem}.\n\n"
        f"Sandbox output:\n{tail}",
    )
