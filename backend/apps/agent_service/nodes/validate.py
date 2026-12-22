"""Phase 3 validation nodes: apply_patch → validate_patch (pause for the sandbox) →
evaluate_validation (SPEC §3.6, §4.1)."""

import shutil
import tempfile
from pathlib import Path
from typing import Any

from django.conf import settings
from langgraph.types import interrupt

from apps.agent_service.state import AgentState
from apps.investigations.models import Investigation, ProposedFix, ValidationStatus
from apps.investigations.models import InvestigationStatus as S
from apps.investigations.status import max_patch_attempts
from apps.sandbox_service.ci_env import ci_environment
from apps.sandbox_service.commands import check_command, is_pytest
from apps.sandbox_service.install import install_commands
from apps.sandbox_service.models import RunKind, RunStatus, SandboxRun
from apps.sandbox_service.services import write_archive

from ..patching import git_apply
from ..redact import redact
from ..validation_policy import evaluate, fingerprints
from .base import NodeContext

VALIDATED_REASON = "Validated: the check passes in the sandbox."
PREEXISTING_REASON = (
    "Validated with pre-existing failures: {fixed} targeted test(s) now pass and nothing new "
    "fails, but {remaining} test(s) that already failed without the patch still fail."
)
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
        envs = {"patched": ci_environment(work, inv.workflow_name)}
        if needs_baseline(inv, check_command(state.get("parsed_log", {}).get("command"))):
            archives["baseline"] = write_archive(
                pristine.root, investigation_id=inv.pk, run_number=inv.run_number, label="baseline"
            )
            installs["baseline"] = install_commands(pristine.root)
            envs["baseline"] = ci_environment(pristine.root, inv.workflow_name)
    finally:
        shutil.rmtree(copy_root, ignore_errors=True)

    command = check_command(state.get("parsed_log", {}).get("command"))
    ctx.summary = f"attempt {attempt} applied; check {' '.join(command)}"
    return {
        "sandbox_archives": archives,
        "check_command": command,
        "sandbox_installs": installs,
        "sandbox_envs": envs,
    }


def _runs(ctx: NodeContext) -> dict[str, SandboxRun]:
    inv = ctx.investigation
    return {
        r.kind: r
        for r in SandboxRun.objects.filter(
            investigation=inv, run_number=inv.run_number, attempt_number=_attempt(ctx)
        )
    }


def _baseline(ctx: NodeContext) -> SandboxRun | None:
    """The run's latest baseline (normally from attempt 1, reused by later attempts)."""
    return latest_baseline(ctx.investigation)


def latest_baseline(inv: Investigation) -> SandboxRun | None:
    return (
        SandboxRun.objects.filter(
            investigation=inv, run_number=inv.run_number, kind=RunKind.BASELINE
        )
        .order_by("-attempt_number")
        .first()
    )


def needs_baseline(inv: Investigation, check: list[str]) -> bool:
    """Run a baseline with this attempt when the run has none yet (attempt 1, or earlier
    attempts never reached the sandbox) or only a stale one: a pytest baseline stored before
    per-test results existed (empty report_status) can't be compared against (SPEC §3.6)."""
    baseline = latest_baseline(inv)
    if baseline is None:
        return True
    return (
        baseline.status == RunStatus.FINISHED
        and is_pytest(list(baseline.check_command or check))
        and not baseline.report_status
    )


def validate_patch(state: AgentState, ctx: NodeContext) -> dict[str, Any]:
    inv = ctx.investigation
    attempt = _attempt(ctx)
    archives = state.get("sandbox_archives", {})
    needed = [RunKind.PATCHED] + ([RunKind.BASELINE] if "baseline" in archives else [])
    installs = state.get("sandbox_installs", {})
    envs = state.get("sandbox_envs", {})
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
                "ci_env": envs.get(kind, {}),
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


ENVIRONMENT_DEPENDENT = (
    "The failing tests fail the same way without a patch and with each of the last two "
    "patches, so the cause is likely in the environment (for example a setting or service CI "
    "provides), not in code BuildFix can change."
)


def _stuck(ctx: NodeContext, patched: SandboxRun) -> bool:
    """audit_1 L6: from attempt 2, the same tests fail in exactly the same way (outcome,
    failure kind, exception) in the baseline, the previous attempt and this one."""
    attempt = _attempt(ctx)
    baseline = _baseline(ctx)
    if attempt < 2 or baseline is None:
        return False
    previous = SandboxRun.objects.filter(
        investigation=ctx.investigation,
        run_number=ctx.investigation.run_number,
        attempt_number=attempt - 1,
        kind=RunKind.PATCHED,
    ).first()
    if previous is None:
        return False
    runs = (baseline, previous, patched)
    if any(r.report_status != "ok" or r.test_results is None for r in runs):
        return False
    now = fingerprints(patched)
    if any(exc in ("", "unknown") for _, _, exc in now.values()):
        return False  # without the exception type "the same way" can't be shown
    return (
        bool(now)
        and now == fingerprints(previous)
        and all(fingerprints(baseline).get(node) == print_ for node, print_ in now.items())
    )


def evaluate_validation(state: AgentState, ctx: NodeContext) -> dict[str, Any]:
    attempt = _attempt(ctx)
    runs = _runs(ctx)
    fix = _fix(ctx)
    baseline = runs.get(RunKind.BASELINE)
    patched = runs[RunKind.PATCHED]

    for run in (baseline, patched):
        if run is not None and run.status == RunStatus.ERROR:
            ctx.summary = f"sandbox error: {run.error[:150]}"
            return {
                "final_status": S.FAILED,
                "status_reason": f"Sandbox error: {run.error}"[:500],
                "retryable": True,
            }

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

    verdict = evaluate(
        baseline=_baseline(ctx),
        patched=patched,
        ci_failures=list(state.get("parsed_log", {}).get("failing_tests", [])),
        claimed=list(state.get("root_cause", {}).get("target_tests", [])),
        changed_files=list(fix.files_changed or []),
    )
    fix.exit_code = patched.exit_code
    fix.validation_output = patched.output_tail
    fix.validation_status = verdict.status
    fix.validation_report = verdict.report
    fix.save(
        update_fields=["validation_status", "validation_output", "validation_report", "exit_code"]
    )
    if verdict.accepted:
        reason = (
            VALIDATED_REASON
            if verdict.status == ValidationStatus.PASSED
            else PREEXISTING_REASON.format(
                fixed=len(verdict.report["targets_fixed"]),
                remaining=len(verdict.report["preexisting_failures"])
                + len(verdict.report["potentially_flaky"]),
            )
        )
        ctx.summary = f"attempt {attempt}: {verdict.status} ({patched.junit or 'no junit'})"
        return {"validated": True, "status_reason": reason}

    ctx.summary = f"attempt {attempt}: {verdict.status}: {verdict.problem[:200]}"
    if verdict.status == ValidationStatus.FAILED and _stuck(ctx, patched):
        return {"final_status": S.UNABLE_TO_FIX, "status_reason": ENVIRONMENT_DEPENDENT}
    tail = patched.output_tail[-FEEDBACK_CHARS:]
    return _retry_or_give_up(
        ctx,
        verdict.problem,
        f"Your previous patch (attempt {attempt}) applied, but it was not accepted: "
        f"{verdict.problem}.\n\nSandbox output:\n{tail}",
    )
