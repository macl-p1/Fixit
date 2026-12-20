"""Phase 3: patch application, baseline + patched sandbox runs, retries, pause/resume."""

from pathlib import Path
from typing import Any

import pytest
from django.test import override_settings

from apps.agent_service.llm.fake import FakeLLMClient
from apps.agent_service.runner import AgentDeps, run_agent
from apps.agent_service.sandbox_dispatch import InlineSandbox
from apps.investigations.models import (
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

pytestmark = pytest.mark.django_db

PASS = SandboxResult(
    phase="test",
    install_ok=True,
    exit_code=0,
    output="1 passed",
    junit={"tests": 1, "failures": 0, "errors": 0, "skipped": 0},
    duration_ms=900,
)
FAIL = SandboxResult(
    phase="test",
    install_ok=True,
    exit_code=1,
    output="FAILED tests/test_cart.py::test_total - assert 4 == 3",
    junit={"tests": 1, "failures": 1, "errors": 0, "skipped": 0},
    duration_ms=900,
)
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
    assert (
        ProposedFix.objects.filter(
            investigation=investigation, validation_status=ValidationStatus.FAILED
        ).count()
        == 3
    )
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
    assert (
        ProposedFix.objects.get(investigation=investigation).validation_status
        != ValidationStatus.PASSED
    )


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
    result = run(investigation, llm, github, sandbox)
    investigation.refresh_from_db()
    assert investigation.status == S.VALIDATING
    assert "__interrupt__" in result
    assert sandbox.submitted == [(investigation.pk, 1, 1)]
    assert (
        SandboxRun.objects.filter(investigation=investigation, status=RunStatus.QUEUED).count() == 2
    )

    # A spurious wake-up while the sandbox is still busy just pauses again, without resubmitting.
    run(investigation, llm, github, sandbox)
    assert sandbox.submitted == [(investigation.pk, 1, 1)]

    execute_pending_runs(investigation.pk, 1, 1, ScriptedExecutor(baseline=FAIL, patched=[PASS]))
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
