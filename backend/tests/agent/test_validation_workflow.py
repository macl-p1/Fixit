"""Phase 3: patch application, baseline + patched sandbox runs, retries, pause/resume."""

from pathlib import Path
from typing import Any

import pytest
from django.test import override_settings

from apps.agent_service.llm.fake import FakeLLMClient
from apps.agent_service.runner import AgentDeps, run_agent
from apps.agent_service.sandbox_dispatch import InlineSandbox
from apps.investigations.models import (
    AgentExecution,
    Investigation,
    ProposedFix,
    StatusChange,
    ValidationStatus,
)
from apps.investigations.models import InvestigationStatus as S
from apps.sandbox_service.executor import SandboxJob, SandboxResult
from apps.sandbox_service.models import RunKind, RunStatus, SandboxRun
from apps.sandbox_service.services import archive_path, execute_pending_runs
from tests.agent.fakes import FakeGitHub
from tests.agent.helpers import SHOP_REPO, make_tarball
from tests.agent.test_workflow import ANALYSIS, CONTEXT_STEP, GOOD, LOG, ROOT, STALE
from tests.factories import GitHubInstallationFactory, InvestigationFactory, RepositoryFactory
from tests.sandbox.fake_runner import ApiRunnerSandbox

pytestmark = pytest.mark.django_db

TARGET = "tests/test_cart.py::test_total"
OTHER = "tests/test_other.py::test_unrelated"
NEW = "tests/test_new.py::test_new"


def outcomes_for(**outcomes: str) -> list[dict[str, Any]]:
    names = {"target": TARGET, "other": OTHER, "new": NEW}
    return [
        {"node_id": names[k], "outcome": v, "classname": "", "duration": 0.01}
        for k, v in outcomes.items()
    ]


def result(exit_code: int, results: list[dict[str, Any]], **extra: Any) -> SandboxResult:
    failures = sum(r["outcome"] == "failed" for r in results)
    return SandboxResult(
        phase="test",
        install_ok=True,
        exit_code=exit_code,
        output=f"{failures} failed" if failures else f"{len(results)} passed",
        junit={"tests": len(results), "failures": failures, "errors": 0, "skipped": 0},
        report_status="ok",
        test_results=results,
        duration_ms=900,
        **{"canary": "skipped", **extra},  # an honest run (audit_2 H1)
    )


PASS = result(0, outcomes_for(target="passed"))
FAIL = result(1, outcomes_for(target="failed"))
FAIL.output = "FAILED tests/test_cart.py::test_total - assert 4 == 3"
NO_INSTALL = SandboxResult(
    phase="install",
    install_ok=False,
    exit_code=1,
    output="ERROR: No matching distribution found for nope",
)
TIMEOUT = SandboxResult(
    phase="test",
    install_ok=True,
    exit_code=124,
    timed_out=True,
    output="[check timed out after 180s]",
)
BROKEN = SandboxResult(phase="setup", error="RuntimeError: Cannot connect to the Docker daemon")


class ScriptedExecutor:
    """Returns scripted results: baseline result, then one result per patched run."""

    def __init__(self, baseline: SandboxResult, patched: list[SandboxResult]) -> None:
        self.baseline = baseline
        self.patched = list(patched)
        self.jobs: list[SandboxJob] = []

    def run(self, job: SandboxJob) -> SandboxResult:
        self.jobs.append(job)
        return self.baseline if job.label.endswith("baseline") else self.patched.pop(0)


class DeferredSandbox:
    """Records submissions without running them, so the graph has to pause."""

    def __init__(self) -> None:
        self.submitted: list[tuple[int, int, int]] = []

    def submit(self, investigation_id: int, run_number: int, attempt: int) -> None:
        self.submitted.append((investigation_id, run_number, attempt))


@pytest.fixture(autouse=True, params=["inline", "job-api"])
def sandbox_path(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Every test runs twice: with InlineSandbox (the services called directly, as the Celery
    worker does) and with a fake sandbox-runner going through the internal job API (Phase 6.3).
    The tests themselves are unchanged; both paths must give the same outcomes."""
    if request.param == "job-api":
        monkeypatch.setitem(globals(), "InlineSandbox", ApiRunnerSandbox)
    return str(request.param)


@pytest.fixture
def investigation() -> Investigation:
    inst = GitHubInstallationFactory(installation_id=77)
    repo = RepositoryFactory(installation=inst, full_name="acme/shop")
    return InvestigationFactory(repository=repo, workflow_run_id=9, commit_sha="a" * 40)


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub(logs={2: LOG}, tarball=make_tarball(SHOP_REPO))


@pytest.fixture(autouse=True)
def _settings(tmp_path: Path) -> Any:
    with override_settings(
        AGENT_CHECKPOINTER="memory",
        AGENT_WORKSPACE_DIR=str(tmp_path / "agent"),
        SHARED_WORKSPACE_DIR=str(tmp_path / "shared"),
        BUILDFIX_MAX_PATCH_ATTEMPTS=3,
    ):
        (tmp_path / "agent").mkdir()
        yield


def run(inv: Investigation, llm: FakeLLMClient, github: FakeGitHub, sandbox: Any) -> dict[str, Any]:
    return run_agent(inv.pk, deps=AgentDeps(llm=llm, github=github, sandbox=sandbox))


def history(inv: Investigation) -> list[str]:
    return list(StatusChange.objects.filter(investigation=inv).values_list("to_status", flat=True))


def test_validated_fix(investigation: Investigation, github: FakeGitHub) -> None:
    executor = ScriptedExecutor(baseline=FAIL, patched=[PASS])
    run(
        investigation,
        FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD]),
        github,
        InlineSandbox(executor),
    )

    investigation.refresh_from_db()
    assert investigation.status == S.COMPLETED  # Phase 4: a validated fix becomes a PR
    assert investigation.status_reason.startswith("Pull request opened: ")
    assert history(investigation) == [
        "fetching_logs",
        "analyzing",
        "generating_patch",
        "validating",
        "creating_pr",
        "completed",
    ]
    fix = ProposedFix.objects.get(investigation=investigation)
    assert fix.validation_status == ValidationStatus.PASSED and fix.exit_code == 0
    assert "1 passed" in fix.validation_output

    runs = {r.kind: r for r in SandboxRun.objects.filter(investigation=investigation)}
    assert set(runs) == {RunKind.BASELINE, RunKind.PATCHED}
    assert runs[RunKind.PATCHED].proposed_fix == fix and runs[RunKind.BASELINE].proposed_fix is None
    assert all(r.status == RunStatus.FINISHED for r in runs.values())

    # The check comes from the CI log; the patched archive really contains the fix.
    patched_job = next(j for j in executor.jobs if j.label.endswith("patched"))
    baseline_job = next(j for j in executor.jobs if j.label.endswith("baseline"))
    assert patched_job.check == ["pytest", "-q"]
    assert patched_job.install[0][:3] == ["python", "-m", "venv"]
    assert (
        b"return sum(items)\n" in patched_job.archive
        and b"sum(items) + 1" not in patched_job.archive
    )
    assert b"sum(items) + 1" in baseline_job.archive
    assert not list(Path(archive_path("x").parent).rglob("*.tar"))  # archives deleted


def test_failed_validation_is_retried_with_the_test_output(
    investigation: Investigation, github: FakeGitHub
) -> None:
    executor = ScriptedExecutor(baseline=FAIL, patched=[FAIL, PASS])
    llm = FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD, GOOD])
    run(investigation, llm, github, InlineSandbox(executor))

    investigation.refresh_from_db()
    assert investigation.status == S.COMPLETED and investigation.retry_count == 1
    fixes = list(ProposedFix.objects.filter(investigation=investigation).order_by("attempt_number"))
    assert [f.validation_status for f in fixes] == [
        ValidationStatus.FAILED,
        ValidationStatus.PASSED,
    ]
    assert "assert 4 == 3" in llm.calls[4].user  # sandbox output fed back to the model
    kinds = list(
        SandboxRun.objects.filter(investigation=investigation)
        .order_by("attempt_number", "kind")
        .values_list("attempt_number", "kind")
    )
    assert kinds == [(1, "baseline"), (1, "patched"), (2, "patched")]  # baseline only once
    assert history(investigation)[-5:] == [
        "retrying",
        "generating_patch",
        "validating",
        "creating_pr",
        "completed",
    ]


def test_three_failed_validations_end_as_unable_to_fix(
    investigation: Investigation, github: FakeGitHub
) -> None:
    executor = ScriptedExecutor(baseline=FAIL, patched=[FAIL, TIMEOUT, FAIL])
    run(
        investigation,
        FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD, GOOD, GOOD]),
        github,
        InlineSandbox(executor),
    )
    investigation.refresh_from_db()
    assert investigation.status == S.UNABLE_TO_FIX
    assert "3 patch attempts" in investigation.status_reason
    statuses = list(
        ProposedFix.objects.filter(investigation=investigation)
        .order_by("attempt_number")
        .values_list("validation_status", flat=True)
    )
    assert statuses == [
        ValidationStatus.FAILED,
        ValidationStatus.INCONCLUSIVE,  # a timeout proves nothing either way
        ValidationStatus.FAILED,
    ]
    timed_out = SandboxRun.objects.get(investigation=investigation, attempt_number=2)
    assert timed_out.timed_out is True


def test_baseline_that_passes_means_not_reproducible(
    investigation: Investigation, github: FakeGitHub
) -> None:
    executor = ScriptedExecutor(baseline=PASS, patched=[PASS])
    run(
        investigation,
        FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD]),
        github,
        InlineSandbox(executor),
    )
    investigation.refresh_from_db()
    assert investigation.status == S.UNABLE_TO_FIX
    assert "passed in the sandbox without any change" in investigation.status_reason
    assert not ProposedFix.objects.filter(investigation=investigation).exists()  # stopped early


def test_dependencies_that_will_not_install(
    investigation: Investigation, github: FakeGitHub
) -> None:
    executor = ScriptedExecutor(baseline=NO_INSTALL, patched=[NO_INSTALL])
    run(
        investigation,
        FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD]),
        github,
        InlineSandbox(executor),
    )
    investigation.refresh_from_db()
    assert investigation.status == S.UNABLE_TO_FIX
    assert "could not be installed" in investigation.status_reason


def test_sandbox_infrastructure_error_fails_visibly(
    investigation: Investigation, github: FakeGitHub
) -> None:
    executor = ScriptedExecutor(baseline=BROKEN, patched=[BROKEN])
    run(
        investigation,
        FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD]),
        github,
        InlineSandbox(executor),
    )
    investigation.refresh_from_db()
    assert investigation.status == S.FAILED
    assert "Docker daemon" in investigation.status_reason


def test_patch_that_does_not_apply_is_retried_before_the_sandbox(
    investigation: Investigation, github: FakeGitHub
) -> None:
    executor = ScriptedExecutor(baseline=FAIL, patched=[PASS])
    run(
        investigation,
        FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, STALE, GOOD]),
        github,
        InlineSandbox(executor),
    )
    investigation.refresh_from_db()
    assert investigation.status == S.COMPLETED and investigation.retry_count == 1
    assert len([j for j in executor.jobs if j.label.endswith("patched")]) == 1


def test_pauses_for_the_sandbox_and_resumes(
    investigation: Investigation, github: FakeGitHub
) -> None:
    sandbox = DeferredSandbox()
    llm = FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD])
    executor = ScriptedExecutor(baseline=FAIL, patched=[PASS])
    # First pause: reproducing the failure (the baseline) before any diagnosis.
    result = run(investigation, llm, github, sandbox)
    investigation.refresh_from_db()
    assert investigation.status == S.ANALYZING
    assert "__interrupt__" in result
    assert sandbox.submitted == [(investigation.pk, 1, 1)]
    queued = SandboxRun.objects.filter(investigation=investigation, status=RunStatus.QUEUED)
    assert list(queued.values_list("kind", flat=True)) == ["baseline"]

    # A spurious wake-up while the sandbox is still busy just pauses again, without resubmitting.
    run(investigation, llm, github, sandbox)
    assert sandbox.submitted == [(investigation.pk, 1, 1)]

    execute_pending_runs(investigation.pk, 1, 1, executor)
    # Second pause: validating the patch (the baseline is reused, only the patched run queues).
    run(investigation, llm, github, sandbox)
    investigation.refresh_from_db()
    assert investigation.status == S.VALIDATING
    assert list(queued.values_list("kind", flat=True)) == ["patched"]

    execute_pending_runs(investigation.pk, 1, 1, executor)
    run(investigation, llm, github, sandbox)  # what the sandbox task's wake-up does
    investigation.refresh_from_db()
    fix = ProposedFix.objects.get(investigation=investigation)
    assert fix.validation_status == ValidationStatus.PASSED
    assert investigation.status == S.COMPLETED
    assert len(llm.calls) == 4  # nothing was re-asked of the model

    run(investigation, FakeLLMClient([]), github, sandbox)  # done: a further wake-up is a no-op


def test_patch_applied_to_a_copy_not_the_pristine_workspace(
    investigation: Investigation, github: FakeGitHub, tmp_path: Path
) -> None:
    executor = ScriptedExecutor(baseline=FAIL, patched=[FAIL, PASS])
    run(
        investigation,
        FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD, GOOD]),
        github,
        InlineSandbox(executor),
    )
    patched_jobs = [j for j in executor.jobs if j.label.endswith("patched")]
    # Attempt 2 starts from the original code again (the first patch is not stacked).
    assert all(job.archive.count(b"return sum(items)\n") == 1 for job in patched_jobs)
    assert not any(p.is_dir() for p in (tmp_path / "agent").iterdir())  # workspaces cleaned up


# -- the test-failure diff, end to end ------------------------------------------------------------


def test_unrelated_preexisting_failure_still_opens_a_clearly_labelled_pr(
    investigation: Investigation, github: FakeGitHub
) -> None:
    executor = ScriptedExecutor(
        baseline=result(1, outcomes_for(target="failed", other="failed")),
        patched=[result(1, outcomes_for(target="passed", other="failed"))],
    )
    run(
        investigation,
        FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD]),
        github,
        InlineSandbox(executor),
    )

    investigation.refresh_from_db()
    assert investigation.status == S.COMPLETED
    fix = ProposedFix.objects.get(investigation=investigation)
    assert fix.validation_status == ValidationStatus.PASSED_WITH_PREEXISTING_FAILURES
    assert fix.validation_report["targets_fixed"] == [TARGET]
    assert fix.validation_report["preexisting_failures"] == [OTHER]
    evaluate = AgentExecution.objects.get(
        investigation=investigation, node_name="evaluate_validation"
    )
    assert "passed_with_preexisting_failures" in evaluate.output_summary
    (body,) = [b["body"] for b in github.pull_bodies.values()]
    assert body.startswith("> [!WARNING]")
    assert OTHER in body and "may remain red" in body
    patched_job = next(j for j in executor.jobs if j.label.endswith("patched"))
    assert patched_job.known_failures == [TARGET, OTHER]


def test_new_failure_is_retried_then_a_clean_patch_passes(
    investigation: Investigation, github: FakeGitHub
) -> None:
    rerun = {"tests": [NEW], "status": "ok", "results": outcomes_for(new="failed")}
    executor = ScriptedExecutor(
        baseline=result(1, outcomes_for(target="failed", new="passed")),
        patched=[
            result(1, outcomes_for(target="passed", new="failed"), rerun=rerun),
            result(0, outcomes_for(target="passed", new="passed")),
        ],
    )
    llm = FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD, GOOD])
    run(investigation, llm, github, InlineSandbox(executor))

    investigation.refresh_from_db()
    assert investigation.status == S.COMPLETED and investigation.retry_count == 1
    first, second = ProposedFix.objects.filter(investigation=investigation).order_by(
        "attempt_number"
    )
    assert first.validation_status == ValidationStatus.FAILED
    assert first.validation_report["new_failures"] == [NEW]
    assert second.validation_status == ValidationStatus.PASSED
    assert NEW in llm.calls[4].user  # the model is told which test it broke


def test_missing_report_never_passes_on_exit_code_alone(
    investigation: Investigation, github: FakeGitHub
) -> None:
    no_report = SandboxResult(
        phase="test", install_ok=True, exit_code=0, output="ok", report_status="missing"
    )
    executor = ScriptedExecutor(baseline=FAIL, patched=[no_report, no_report, no_report])
    run(
        investigation,
        FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD, GOOD, GOOD]),
        github,
        InlineSandbox(executor),
    )
    investigation.refresh_from_db()
    assert investigation.status == S.UNABLE_TO_FIX
    assert not github.pulls
    assert set(
        ProposedFix.objects.filter(investigation=investigation).values_list(
            "validation_status", flat=True
        )
    ) == {ValidationStatus.INCONCLUSIVE}


# -- L4 and the baseline: never compare against missing or stale evidence --------------------------


def test_baseline_runs_on_the_first_attempt_that_reaches_the_sandbox(
    investigation: Investigation, github: FakeGitHub
) -> None:
    executor = ScriptedExecutor(baseline=FAIL, patched=[PASS])
    run(
        investigation,
        FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, STALE, GOOD]),  # attempt 1 doesn't apply
        github,
        InlineSandbox(executor),
    )
    kinds = list(
        SandboxRun.objects.filter(investigation=investigation).values_list("attempt_number", "kind")
    )
    # Item 3: the baseline runs before any patch (attempt 1); attempt 2's patch reuses it.
    assert sorted(kinds) == [(1, "baseline"), (2, "patched")]


def test_needs_baseline(investigation: Investigation) -> None:
    from apps.agent_service.nodes.validate import needs_baseline

    check = ["pytest", "-q"]
    assert needs_baseline(investigation, check)  # none yet

    def baseline(attempt: int, report: str, command: list[str]) -> SandboxRun:
        return SandboxRun.objects.create(
            investigation=investigation,
            run_number=1,
            attempt_number=attempt,
            kind=RunKind.BASELINE,
            status=RunStatus.FINISHED,
            check_command=command,
            report_status=report,
        )

    baseline(1, "", check)  # stored before per-test results existed: stale
    assert needs_baseline(investigation, check)
    baseline(2, "ok", check)  # a fresh one replaces it
    assert not needs_baseline(investigation, check)


def test_stale_lint_baseline_is_still_usable(investigation: Investigation) -> None:
    from apps.agent_service.nodes.validate import needs_baseline

    SandboxRun.objects.create(
        investigation=investigation,
        run_number=1,
        attempt_number=1,
        kind=RunKind.BASELINE,
        status=RunStatus.FINISHED,
        check_command=["ruff", "check", "."],
        report_status="",
    )
    assert not needs_baseline(investigation, ["ruff", "check", "."])  # no per-test report anyway


# -- H4 end to end: a potentially flaky new failure never opens a PR --------------------------------


def test_potentially_flaky_new_failure_never_opens_a_pr(
    investigation: Investigation, github: FakeGitHub
) -> None:
    flaky = {"tests": [NEW], "status": "ok", "results": outcomes_for(new="passed")}
    after = result(1, outcomes_for(target="passed", other="failed", new="failed"), rerun=flaky)
    executor = ScriptedExecutor(
        baseline=result(1, outcomes_for(target="failed", other="failed", new="passed")),
        patched=[after, after, after],
    )
    run(
        investigation,
        FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD, GOOD, GOOD]),
        github,
        InlineSandbox(executor),
    )
    investigation.refresh_from_db()
    assert investigation.status == S.UNABLE_TO_FIX
    assert not github.pulls
    fixes = ProposedFix.objects.filter(investigation=investigation)
    assert {f.validation_status for f in fixes} == {ValidationStatus.INCONCLUSIVE}
    assert all(f.validation_report["potentially_flaky"] == [NEW] for f in fixes)


# -- CI env pass-through (SPEC §3.6) --------------------------------------------------------------

CI_WORKFLOW = (
    "name: CI\non: push\nenv:\n  INVOICE_CURRENCY: USD\n  TOKEN: ${{ secrets.T }}\n"
    "jobs:\n  test:\n    runs-on: ubuntu-latest\n    steps: []\n"
)
CI_ENV_PATCH = GOOD.patch + (
    "--- a/.github/workflows/ci.yml\n+++ b/.github/workflows/ci.yml\n"
    "@@ -3,3 +3,3 @@\n env:\n-  INVOICE_CURRENCY: USD\n+  INVOICE_CURRENCY: EUR\n"
    "   TOKEN: ${{ secrets.T }}\n"
)


@override_settings(BUILDFIX_ALLOW_WORKFLOW_CHANGES=True)
def test_ci_env_reaches_the_sandbox_from_each_side_of_the_patch(
    investigation: Investigation,
) -> None:
    """The baseline gets the original workflow's env, the patched run the patched workflow's,
    so a fix made in CI config is validated; expressions (secrets) never get through."""
    github = FakeGitHub(
        logs={2: LOG},
        tarball=make_tarball({**SHOP_REPO, ".github/workflows/ci.yml": CI_WORKFLOW}),
    )
    root = ROOT.model_copy(
        update={"affected_files": ["src/shop/cart.py", ".github/workflows/ci.yml"]}
    )
    patch = GOOD.model_copy(
        update={
            "patch": CI_ENV_PATCH,
            "files_changed": ["src/shop/cart.py", ".github/workflows/ci.yml"],
        }
    )
    executor = ScriptedExecutor(baseline=FAIL, patched=[PASS])
    run(
        investigation,
        FakeLLMClient([ANALYSIS, CONTEXT_STEP, root, patch]),
        github,
        InlineSandbox(executor),
    )
    envs = {job.label.rsplit("-", 1)[-1]: job.env for job in executor.jobs}
    assert envs == {"baseline": {"INVOICE_CURRENCY": "USD"}, "patched": {"INVOICE_CURRENCY": "EUR"}}
    stored = {r.kind: r.ci_env for r in SandboxRun.objects.filter(investigation=investigation)}
    assert stored == {
        RunKind.BASELINE: {"INVOICE_CURRENCY": "USD"},
        RunKind.PATCHED: {"INVOICE_CURRENCY": "EUR"},
    }


def test_repo_without_workflow_env_gives_the_sandbox_none(
    investigation: Investigation, github: FakeGitHub
) -> None:
    executor = ScriptedExecutor(baseline=FAIL, patched=[PASS])
    run(
        investigation,
        FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD]),
        github,
        InlineSandbox(executor),
    )
    assert [job.env for job in executor.jobs] == [{}, {}]


def test_workflow_changes_are_refused_by_default(investigation: Investigation) -> None:
    """audit_1 H3: with BUILDFIX_ALLOW_WORKFLOW_CHANGES off (the default), a patch that edits
    the workflow is rejected before the sandbox and the agent retries with a code-only fix."""
    github = FakeGitHub(
        logs={2: LOG},
        tarball=make_tarball({**SHOP_REPO, ".github/workflows/ci.yml": CI_WORKFLOW}),
    )
    root = ROOT.model_copy(
        update={"affected_files": ["src/shop/cart.py", ".github/workflows/ci.yml"]}
    )
    with_ci = GOOD.model_copy(
        update={
            "patch": CI_ENV_PATCH,
            "files_changed": ["src/shop/cart.py", ".github/workflows/ci.yml"],
        }
    )
    executor = ScriptedExecutor(baseline=FAIL, patched=[PASS])
    run(
        investigation,
        FakeLLMClient([ANALYSIS, CONTEXT_STEP, root, with_ci, GOOD]),
        github,
        InlineSandbox(executor),
    )
    fixes = list(ProposedFix.objects.filter(investigation=investigation).order_by("pk"))
    assert fixes[0].validation_status == ValidationStatus.REJECTED
    assert "workflow" in fixes[0].validation_output
    assert fixes[-1].validation_status == ValidationStatus.PASSED
    assert ".github" not in fixes[-1].patch


# -- attempts: no early stop, every earlier attempt's errors in the next prompt -----------------------

STALE_OK = GOOD.model_copy(update={"explanation": "Drop the + 1 (second try)."})

ENV_FAIL = result(
    1,
    [
        {
            "node_id": TARGET,
            "outcome": "failed",
            "classname": "",
            "duration": 0.01,
            "failure": {"kind": "call", "exception": "KeyError"},
        }
    ],
)


def test_identical_failures_use_all_three_attempts_and_never_a_fourth(
    investigation: Investigation, github: FakeGitHub
) -> None:
    """The early stop is gone (owner's decision, 2026-12-22): a test that fails the same way
    after every patch still gets all 3 attempts, then the run ends."""
    executor = ScriptedExecutor(baseline=ENV_FAIL, patched=[ENV_FAIL, ENV_FAIL, ENV_FAIL])
    llm = FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD, STALE_OK, GOOD])
    run(investigation, llm, github, InlineSandbox(executor))
    investigation.refresh_from_db()
    assert investigation.status == S.UNABLE_TO_FIX
    assert investigation.status_reason.startswith("All 3 patch attempts failed validation")
    patched = SandboxRun.objects.filter(investigation=investigation, kind=RunKind.PATCHED)
    assert patched.count() == 3
    assert len([c for c in llm.calls if c.schema.__name__ == "PatchProposal"]) == 3


def test_each_attempt_sees_every_earlier_attempts_errors(
    investigation: Investigation, github: FakeGitHub
) -> None:
    """Attempt 3 gets attempt 1's refusal and attempt 2's sandbox output, not only the last."""
    from tests.agent.test_workflow import CI_CHANGE

    second = result(1, outcomes_for(target="failed"))
    second.output = "E   AssertionError: SECOND-ATTEMPT-MARKER"
    executor = ScriptedExecutor(baseline=FAIL, patched=[second, PASS])
    llm = FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, CI_CHANGE, GOOD, STALE_OK])
    run(investigation, llm, github, InlineSandbox(executor))
    calls = [c for c in llm.calls if c.schema.__name__ == "PatchProposal"]
    assert len(calls) == 3
    third = calls[2].user
    assert "attempt 1" in third and "not allowed" in third  # attempt 1: refused by the rules
    assert "attempt 2" in third and "SECOND-ATTEMPT-MARKER" in third  # attempt 2: sandbox log
    assert third.index("attempt 1") < third.index("attempt 2")
    assert "SECOND-ATTEMPT-MARKER" not in calls[1].user  # nothing from the future


def test_environment_guidance_stays_for_every_later_attempt(
    investigation: Investigation, github: FakeGitHub
) -> None:
    """Field test S7 run 2: after a workflow refusal (attempt 1) and a sandbox failure
    (attempt 2), attempt 3 must still be told to leave environment-only failures alone."""
    from tests.agent.test_workflow import CI_CHANGE

    executor = ScriptedExecutor(baseline=FAIL, patched=[FAIL, PASS])
    llm = FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, CI_CHANGE, GOOD, STALE_OK])
    run(investigation, llm, github, InlineSandbox(executor))
    patch_calls = [c for c in llm.calls if c.schema.__name__ == "PatchProposal"]
    assert len(patch_calls) == 3
    guidance = "Leave failures that need an environment change"
    assert guidance not in patch_calls[0].user
    assert guidance in patch_calls[1].user
    assert guidance in patch_calls[2].user  # after a sandbox failure, not a refusal


# -- item 3 (2026-12-22): reproduce the failure in the sandbox before diagnosing -----------------


def test_the_failure_is_reproduced_before_the_diagnosis(
    investigation: Investigation, github: FakeGitHub
) -> None:
    executor = ScriptedExecutor(baseline=FAIL, patched=[PASS])
    llm = FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD])
    run(investigation, llm, github, InlineSandbox(executor))
    assert executor.jobs[0].label.endswith("baseline")  # before any patch
    root_call = next(c for c in llm.calls if c.schema.__name__ == "RootCause")
    assert "assert 4 == 3" in root_call.user  # the model sees the real sandbox output
    patch_call = next(c for c in llm.calls if c.schema.__name__ == "PatchProposal")
    assert "assert 4 == 3" in patch_call.user
    baselines = SandboxRun.objects.filter(investigation=investigation, kind=RunKind.BASELINE)
    assert baselines.count() == 1  # reused by validation, not run twice
    investigation.refresh_from_db()
    assert investigation.status == S.COMPLETED


def test_a_failure_that_does_not_reproduce_stops_before_any_diagnosis(
    investigation: Investigation, github: FakeGitHub
) -> None:
    executor = ScriptedExecutor(baseline=PASS, patched=[])
    llm = FakeLLMClient([ANALYSIS, CONTEXT_STEP])
    run(investigation, llm, github, InlineSandbox(executor))
    investigation.refresh_from_db()
    assert investigation.status == S.UNABLE_TO_FIX
    assert [c.schema.__name__ for c in llm.calls] == ["ErrorAnalysis", "ContextReport"]


# -- item 4 (2026-12-22): a patch that only edits the failing test is refused --------------------

TEST_ONLY = GOOD.model_copy(
    update={
        "patch": (
            "--- a/tests/test_cart.py\n+++ b/tests/test_cart.py\n@@ -1,5 +1,5 @@\n"
            " from shop.cart import cart_total\n \n \n def test_total():\n"
            "-    assert cart_total([1, 2]) == 3\n+    assert cart_total([1, 2]) == 4\n"
        ),
        "files_changed": ["tests/test_cart.py"],
    }
)


def test_a_patch_that_only_edits_the_failing_test_is_refused(
    investigation: Investigation, github: FakeGitHub
) -> None:
    executor = ScriptedExecutor(baseline=FAIL, patched=[PASS])
    llm = FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, TEST_ONLY, GOOD])
    run(investigation, llm, github, InlineSandbox(executor))
    fixes = list(ProposedFix.objects.filter(investigation=investigation).order_by("attempt_number"))
    assert fixes[0].validation_status == ValidationStatus.REJECTED
    assert "only changes the failing test" in fixes[0].validation_output
    assert fixes[1].validation_status == ValidationStatus.PASSED
    assert "src/shop/cart.py" in fixes[1].patch


@override_settings(BUILDFIX_ALLOW_TEST_ONLY_FIXES=True)
def test_test_only_fixes_can_be_allowed(investigation: Investigation, github: FakeGitHub) -> None:
    executor = ScriptedExecutor(baseline=FAIL, patched=[PASS])
    llm = FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, TEST_ONLY])
    run(investigation, llm, github, InlineSandbox(executor))
    fix = ProposedFix.objects.get(investigation=investigation)
    assert fix.validation_status == ValidationStatus.PASSED


# -- field test itsdangerous: tests that can't run because a test dependency is missing -------


def _collection_error(node: str) -> dict[str, Any]:
    return {
        "node_id": node,
        "outcome": "error",
        "classname": "",
        "duration": 0.0,
        "failure": {"kind": "collection", "exception": "ModuleNotFoundError"},
        "collection_error": True,
    }


def _no_module(module: str, results: list[dict[str, Any]]) -> SandboxResult:
    missing = result(2, results)
    missing.output = (
        "ImportError while importing test module '/work/tests/test_cart.py'.\n"
        f"E   ModuleNotFoundError: No module named '{module}'\n"
        "!!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!"
    )
    return missing


def test_a_missing_test_dependency_stops_before_any_model_call(
    investigation: Investigation, github: FakeGitHub
) -> None:
    baseline = _no_module("freezegun", [_collection_error("tests/test_cart.py")])
    llm = FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD])
    run(investigation, llm, github, InlineSandbox(ScriptedExecutor(baseline, [PASS])))
    investigation.refresh_from_db()
    assert investigation.status == S.UNABLE_TO_FIX
    assert "freezegun" in investigation.status_reason
    assert "test dependency" in investigation.status_reason
    assert not ProposedFix.objects.filter(investigation=investigation).exists()


def test_a_missing_module_inside_the_repository_is_still_diagnosed(
    investigation: Investigation, github: FakeGitHub
) -> None:
    """A rename that breaks imports (S2) is a code bug BuildFix should fix, not a missing
    dependency: the module's top-level package (src/shop) is in the repository."""
    baseline = _no_module("shop.pricing", [_collection_error("tests/test_cart.py")])
    llm = FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD])
    run(investigation, llm, github, InlineSandbox(ScriptedExecutor(baseline, [PASS])))
    investigation.refresh_from_db()
    assert "test dependency" not in investigation.status_reason
    assert ProposedFix.objects.filter(investigation=investigation).exists()


def test_a_missing_dependency_with_tests_that_ran_is_still_diagnosed(
    investigation: Investigation, github: FakeGitHub
) -> None:
    baseline = _no_module(
        "freezegun", [_collection_error("tests/test_timed.py"), *outcomes_for(target="failed")]
    )
    llm = FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD])
    run(investigation, llm, github, InlineSandbox(ScriptedExecutor(baseline, [PASS])))
    investigation.refresh_from_db()
    assert "test dependency" not in investigation.status_reason
    assert ProposedFix.objects.filter(investigation=investigation).exists()


def test_the_repositorys_own_package_not_importable_stops_early(
    investigation: Investigation, github: FakeGitHub
) -> None:
    """Field test S11: nothing ran because the src/ package itself can't be imported (it wasn't
    installed). Diagnosing that cost 385k tokens and produced a made-up bug; stop instead."""
    baseline = _no_module("shop", [_collection_error("tests/test_cart.py")])
    llm = FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD])
    run(investigation, llm, github, InlineSandbox(ScriptedExecutor(baseline, [PASS])))
    investigation.refresh_from_db()
    assert investigation.status == S.UNABLE_TO_FIX
    assert "`shop`" in investigation.status_reason
    assert "isn't installed" in investigation.status_reason
    assert not ProposedFix.objects.filter(investigation=investigation).exists()


# -- field test S12: the failing step isn't a check BuildFix can run ---------------------------

SHELL_STEP_LOG = """\
2024-05-01T10:00:06.0000000Z ##[group]Run test -f RELEASE_NOTES.md || (echo 'RELEASE_NOTES.md is missing' && exit 1)
2024-05-01T10:00:06.3000000Z ##[endgroup]
2024-05-01T10:00:06.4000000Z RELEASE_NOTES.md is missing
2024-05-01T10:00:06.5000000Z ##[error]Process completed with exit code 1.
"""


def test_a_failing_step_buildfix_cant_run_stops_before_the_sandbox(
    investigation: Investigation,
) -> None:
    github = FakeGitHub(logs={2: SHELL_STEP_LOG}, tarball=make_tarball(SHOP_REPO))
    executor = ScriptedExecutor(baseline=PASS, patched=[PASS])
    run(
        investigation,
        FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD]),
        github,
        InlineSandbox(executor),
    )
    investigation.refresh_from_db()
    assert investigation.status == S.UNABLE_TO_FIX
    assert "test -f RELEASE_NOTES.md" in investigation.status_reason
    assert "isn't a check BuildFix can run" in investigation.status_reason
    assert executor.jobs == []  # the sandbox was never used
    assert not ProposedFix.objects.filter(investigation=investigation).exists()


@pytest.mark.parametrize(
    "command",
    ["uv run --locked tox run -e py3.13", "make test", "python -m unittest discover"],
)
def test_a_python_test_step_buildfix_cant_run_as_is_still_falls_back(
    investigation: Investigation, command: str
) -> None:
    log = SHELL_STEP_LOG.replace(
        "test -f RELEASE_NOTES.md || (echo 'RELEASE_NOTES.md is missing' && exit 1)", command
    )
    github = FakeGitHub(logs={2: log}, tarball=make_tarball(SHOP_REPO))
    executor = ScriptedExecutor(baseline=FAIL, patched=[PASS])
    run(
        investigation,
        FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD]),
        github,
        InlineSandbox(executor),
    )
    investigation.refresh_from_db()
    assert "isn't a check BuildFix can run" not in investigation.status_reason
    assert executor.jobs  # ran the default pytest check


# -- field test S10: the failing step runs in a subfolder; a check that can't run at all ----------

SUBDIR_WORKFLOW = (
    "name: CI\non: push\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n"
    "      - run: pytest -q\n        working-directory: tests\n"
)


def test_the_steps_working_directory_reaches_every_sandbox_run(
    investigation: Investigation,
) -> None:
    github = FakeGitHub(
        logs={2: LOG},
        tarball=make_tarball({**SHOP_REPO, ".github/workflows/ci.yml": SUBDIR_WORKFLOW}),
    )
    executor = ScriptedExecutor(baseline=FAIL, patched=[PASS])
    run(
        investigation,
        FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD]),
        github,
        InlineSandbox(executor),
    )
    assert [job.workdir for job in executor.jobs] == ["tests", "tests"]
    assert {r.check_workdir for r in SandboxRun.objects.filter(investigation=investigation)} == {
        "tests"
    }


def test_without_a_working_directory_the_check_runs_at_the_repo_root(
    investigation: Investigation, github: FakeGitHub
) -> None:
    executor = ScriptedExecutor(baseline=FAIL, patched=[PASS])
    run(
        investigation,
        FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD]),
        github,
        InlineSandbox(executor),
    )
    assert [job.workdir for job in executor.jobs] == ["", ""]


@pytest.mark.parametrize(
    ("code", "line"),
    [
        (4, "ERROR: file or directory not found: test_shop"),
        (5, "no tests ran in 0.01s"),
    ],
)
def test_a_check_that_cannot_run_any_test_stops_before_any_patch(
    investigation: Investigation, github: FakeGitHub, code: int, line: str
) -> None:
    """Field test S10: the baseline already showed pytest couldn't run (bad arguments, or
    nothing collected), yet three patches were generated and validated (30 minutes, 370k
    tokens). Stop after the baseline instead."""
    baseline = result(code, [])
    baseline.output = f"$ python -m pytest -q test_shop\n\n{line}\n"
    executor = ScriptedExecutor(baseline=baseline, patched=[PASS])
    llm = FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD])
    run(investigation, llm, github, InlineSandbox(executor))
    investigation.refresh_from_db()
    assert investigation.status == S.UNABLE_TO_FIX
    assert "couldn't run any test" in investigation.status_reason
    assert line.split(":")[0] in investigation.status_reason
    assert not ProposedFix.objects.filter(investigation=investigation).exists()
    assert len(executor.jobs) == 1  # the baseline only


def test_a_pytest_exit_4_after_tests_ran_is_still_diagnosed(
    investigation: Investigation, github: FakeGitHub
) -> None:
    baseline = result(4, outcomes_for(target="failed"))
    llm = FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD])
    run(investigation, llm, github, InlineSandbox(ScriptedExecutor(baseline, [PASS])))
    investigation.refresh_from_db()
    assert "couldn't run any test" not in investigation.status_reason
    assert ProposedFix.objects.filter(investigation=investigation).exists()
