"""Phase 3 validation nodes: apply_patch → validate_patch (pause for the sandbox) →
evaluate_validation (SPEC §3.6, §4.1)."""

import re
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
from apps.sandbox_service.ci_env import ci_environment, ci_workdir
from apps.sandbox_service.commands import DEFAULT_CHECK, check_command, is_pytest
from apps.sandbox_service.install import install_commands
from apps.sandbox_service.models import RunKind, RunStatus, SandboxRun
from apps.sandbox_service.services import write_archive

from ..patching import git_apply
from ..redact import redact
from ..validation_policy import evaluate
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


def _retry_or_give_up(
    ctx: NodeContext, problem: str, feedback: str, history: list[str] | None = None
) -> dict[str, Any]:
    if _attempt(ctx) >= max_patch_attempts():
        return {
            "final_status": S.UNABLE_TO_FIX,
            "status_reason": (
                f"All {max_patch_attempts()} patch attempts failed validation. "
                f"Last problem: {problem}"
            )[:500],
        }
    return {
        "validation_output": problem,
        "patch_feedback": feedback,
        # Every attempt's problem and log goes to the next attempt, not only the last one.
        "feedback_history": [*(history or []), feedback],
    }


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
                list(state.get("feedback_history", [])),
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
        workdir = ci_workdir(
            pristine.root, inv.workflow_name, state.get("parsed_log", {}).get("command")
        )
    finally:
        shutil.rmtree(copy_root, ignore_errors=True)

    command = check_command(state.get("parsed_log", {}).get("command"))
    ctx.summary = f"attempt {attempt} applied; check {' '.join(command)}"
    return {
        "sandbox_archives": archives,
        "check_command": command,
        "sandbox_installs": installs,
        "sandbox_envs": envs,
        "check_workdir": workdir,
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


REPRODUCTION_CHARS = 6000


def reproduce_failure(state: AgentState, ctx: NodeContext) -> dict[str, Any]:
    """Run the failing check in the sandbox before any diagnosis (item 3, 2026-12-22), so the
    root cause and the patch are written against real output. This is the run's baseline:
    validation reuses it. Code decides what runs; the model gets only the redacted output.
    A check that passes or can't install stops here, before any tokens go to a patch."""
    if ctx.deps.sandbox is None:
        return {}
    inv = ctx.investigation
    step = unsupported_step(state.get("parsed_log", {}))
    if step:
        ctx.summary = "the failing step isn't a check BuildFix can run"
        return {
            "final_status": S.UNABLE_TO_FIX,
            "status_reason": (
                f"The failing CI step (`{step}`) isn't a check BuildFix can run: BuildFix "
                "reproduces and fixes failing pytest, ruff, flake8 and mypy checks. Nothing was "
                "run in the sandbox and no fix is proposed."
            )[:500],
        }
    if latest_baseline(inv) is None:
        workspace = ctx.workspace()
        command = check_command(state.get("parsed_log", {}).get("command"))
        archive = write_archive(
            workspace.root, investigation_id=inv.pk, run_number=inv.run_number, label="baseline"
        )
        SandboxRun.objects.get_or_create(
            investigation=inv,
            run_number=inv.run_number,
            attempt_number=1,
            kind=RunKind.BASELINE,
            defaults={
                "archive": archive,
                "check_command": command,
                "install_commands": install_commands(workspace.root),
                "ci_env": ci_environment(workspace.root, inv.workflow_name),
                "check_workdir": ci_workdir(
                    workspace.root,
                    inv.workflow_name,
                    state.get("parsed_log", {}).get("command"),
                ),
            },
        )
        ctx.deps.sandbox.submit(inv.pk, inv.run_number, 1)
    baseline = latest_baseline(inv)
    while baseline is None or not baseline.is_done:
        ctx.summary = "waiting for the sandbox to reproduce the failure"
        interrupt({"waiting_for": "sandbox", "investigation": inv.pk, "attempt": 1})
        baseline = latest_baseline(inv)
    if baseline.status == RunStatus.ERROR:
        ctx.summary = f"sandbox error: {baseline.error[:150]}"
        return {
            "final_status": S.FAILED,
            "status_reason": f"Sandbox error: {baseline.error}"[:500],
            "retryable": True,
        }
    if not baseline.install_ok:
        ctx.summary = "baseline: dependencies could not be installed"
        return {
            "final_status": S.UNABLE_TO_FIX,
            "status_reason": "The repository's dependencies could not be installed in the sandbox.",
        }
    if baseline.exit_code == 0 and not baseline.timed_out:
        ctx.summary = "baseline passed: not reproducible"
        return {"final_status": S.UNABLE_TO_FIX, "status_reason": NOT_REPRODUCIBLE}
    cannot_run = check_could_not_run(baseline)
    if cannot_run:
        ctx.summary = f"baseline: pytest couldn't run any test (exit {baseline.exit_code})"
        return {
            "final_status": S.UNABLE_TO_FIX,
            "status_reason": (
                f"The failing check couldn't run any test in the sandbox (pytest exit "
                f"{baseline.exit_code}: {cannot_run}), so no fix can be validated. BuildFix "
                "runs the CI step's command in its working-directory with the workflow's plain "
                "env; a step that depends on earlier steps or a matrix can't be reproduced."
            )[:500],
        }
    root = ctx.workspace().root
    own = own_package_not_installed(baseline, root)
    if own:
        ctx.summary = f"baseline: no test could run, the package `{own}` can't be imported"
        return {
            "final_status": S.UNABLE_TO_FIX,
            "status_reason": (
                f"The project's tests can't run in the sandbox: its own package `{own}` (under "
                "src/) isn't installed, so pytest stopped before running any test. BuildFix "
                "installs the project when pyproject.toml has a [project] table or there is a "
                "setup.py."
            )[:500],
        }
    missing = missing_test_dependencies(baseline, root)
    if missing:
        names = ", ".join(f"`{m}`" for m in missing)
        ctx.summary = f"baseline: no test could run, missing {names}"
        return {
            "final_status": S.UNABLE_TO_FIX,
            "status_reason": (
                f"The project's tests can't run in the sandbox: test dependency {names} isn't "
                "installed, so pytest stopped before running any test. BuildFix installs "
                "requirements*.txt, the project with its [test] extra, and a dependency group "
                "named tests, test or testing; declare it in one of those."
            )[:500],
        }
    ctx.summary = f"reproduced: exit {baseline.exit_code} ({baseline.junit or 'no junit'})"
    return {"reproduction": redact(baseline.output_tail or "")[-REPRODUCTION_CHARS:]}


# A step that mentions one of these is a Python check BuildFix can't run as written (tox, uv,
# make...): the default `python -m pytest -q` stands in for it.
_PYTHON_TOOL = re.compile(
    r"\b(?:pytest|py\.test|tox|nox|python3?|unittest|mypy|ruff|flake8|pylint|pyright|hatch|"
    r"poetry|pdm|uv|uvx|pip|make|coverage)\b"
)


def unsupported_step(parsed_log: dict[str, Any]) -> str:
    """Field test S12: the failing step's command, when it clearly isn't a Python check (a
    shell test, a build or release step): not an allowed check, no failing tests in the log,
    and no Python tool named. Running the default pytest instead would "pass" and blame the
    environment. "" otherwise."""
    raw = str(parsed_log.get("command") or "").strip()
    if not raw or parsed_log.get("failing_tests"):
        return ""
    if check_command(raw) != DEFAULT_CHECK or _PYTHON_TOOL.search(raw):
        return ""
    return redact(raw)[:200]


_NO_MODULE = re.compile(r"ModuleNotFoundError: No module named '([A-Za-z_][\w.]*)'")


# pytest's exit codes for "bad arguments or configuration" and "no tests collected".
_PYTEST_USAGE_ERROR, _PYTEST_NO_TESTS = 4, 5
_PYTEST_ERROR_LINE = re.compile(r"^(?:ERROR: .+|no tests ran.*)$", re.MULTILINE)


def check_could_not_run(baseline: SandboxRun) -> str:
    """Field test S10: the baseline's pytest stopped before running a single test because of
    its arguments or configuration (exit 4) or found nothing to run (exit 5). No patch can be
    validated against that, so diagnosing it only burns tokens. Returns pytest's own message
    (redacted, short), or "" when the run says anything else."""
    if baseline.timed_out or baseline.exit_code not in (_PYTEST_USAGE_ERROR, _PYTEST_NO_TESTS):
        return ""
    if not is_pytest(list(baseline.check_command or [])) or baseline.test_results:
        return ""
    lines = _PYTEST_ERROR_LINE.findall(baseline.output_tail or "")
    return redact(lines[-1].strip())[:200] if lines else "no test ran"


def missing_test_dependencies(baseline: SandboxRun, root: Path) -> list[str]:
    """Field test itsdangerous (2026-12-22): third-party modules whose absence kept every test
    from running. Only when no test ran (every result is a collection error) and every missing
    module is outside the repository; a module the repository should provide (a broken rename,
    S2) is a code bug to diagnose. Empty when the run says anything else."""
    results = baseline.test_results or []
    if not results or not all(t.get("collection_error") for t in results):
        return []
    names = list(dict.fromkeys(_NO_MODULE.findall(baseline.output_tail or "")))
    if not names:
        return []
    tops = [n.split(".", 1)[0] for n in names]
    for top in tops:
        for base in (root, root / "src"):
            if (base / top).is_dir() or (base / f"{top}.py").is_file():
                return []
    return list(dict.fromkeys(tops))


def own_package_not_installed(baseline: SandboxRun, root: Path) -> str:
    """Field test S11: no test ran because the repository's own src/ package can't be imported
    at all (``No module named 'pkg'``, not a submodule), which means it isn't installed, not
    that the code is wrong. "" when the run says anything else."""
    results = baseline.test_results or []
    if not results or not all(t.get("collection_error") for t in results):
        return ""
    names = set(_NO_MODULE.findall(baseline.output_tail or ""))
    if len(names) != 1:
        return ""
    (name,) = names
    if "." in name or (root / name).exists() or (root / f"{name}.py").exists():
        return ""
    return name if (root / "src" / name).is_dir() else ""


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
                "check_workdir": state.get("check_workdir", ""),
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
        patch=fix.patch or "",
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
    tail = patched.output_tail[-FEEDBACK_CHARS:]
    return _retry_or_give_up(
        ctx,
        verdict.problem,
        f"Your previous patch (attempt {attempt}) applied, but it was not accepted: "
        f"{verdict.problem}.\n\nSandbox output:\n{tail}",
        list(state.get("feedback_history", [])),
    )
