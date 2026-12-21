"""SandboxRun persistence, the hand-off folder, and the sandbox task (no Docker needed)."""

import io
import tarfile
from pathlib import Path
from typing import Any

import pytest
from django.db import IntegrityError, transaction
from django.test import override_settings

from apps.sandbox_service import tasks as sandbox_tasks
from apps.sandbox_service.executor import SandboxJob, SandboxResult
from apps.sandbox_service.models import RunKind, RunStatus, SandboxRun
from apps.sandbox_service.services import archive_path, execute_pending_runs, write_archive
from tests.factories import InvestigationFactory, ProposedFixFactory

pytestmark = pytest.mark.django_db


class RecordingExecutor:
    def __init__(self, results: dict[str, SandboxResult] | None = None) -> None:
        self.jobs: list[SandboxJob] = []
        self.results = results or {}

    def run(self, job: SandboxJob) -> SandboxResult:
        self.jobs.append(job)
        kind = "baseline" if job.label.endswith("baseline") else "patched"
        return self.results.get(
            kind,
            SandboxResult(
                phase="test",
                install_ok=True,
                exit_code=0,
                output="1 passed",
                junit={"tests": 1, "failures": 0, "errors": 0, "skipped": 0},
                duration_ms=1500,
            ),
        )


@pytest.fixture(autouse=True)
def shared_dir(tmp_path: Path) -> Any:
    with override_settings(SHARED_WORKSPACE_DIR=str(tmp_path / "shared")):
        yield tmp_path / "shared"


def make_workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "a.py").write_text("x = 1\n")
    (root / "link").symlink_to("/etc/passwd")
    return root


def queue_run(kind: RunKind, archive: str, attempt: int = 1) -> SandboxRun:
    inv = InvestigationFactory()
    fix = (
        ProposedFixFactory(investigation=inv, attempt_number=attempt)
        if kind == RunKind.PATCHED
        else None
    )
    return SandboxRun.objects.create(
        investigation=inv,
        proposed_fix=fix,
        run_number=1,
        attempt_number=attempt,
        kind=kind,
        archive=archive,
        check_command=["pytest", "-q"],
        install_commands=[["python", "-m", "venv", "--system-site-packages", "/deps/venv"]],
    )


def test_write_archive_has_relative_paths_and_no_links(tmp_path: Path, shared_dir: Path) -> None:
    name = write_archive(
        make_workspace(tmp_path), investigation_id=5, run_number=1, label="attempt-1"
    )
    assert name == "inv-5-run-1/attempt-1.tar"
    with tarfile.open(shared_dir / name) as tar:
        assert tar.getnames() == ["pkg/a.py"]


def test_archive_path_is_confined(shared_dir: Path) -> None:
    assert archive_path("inv-1-run-1/attempt-1.tar") == shared_dir / "inv-1-run-1/attempt-1.tar"
    for bad in ("../x.tar", "/etc/passwd", "inv-1/../../x.tar"):
        with pytest.raises(ValueError):
            archive_path(bad)


def test_one_run_per_kind_and_attempt() -> None:
    run = queue_run(RunKind.BASELINE, "a.tar")
    with pytest.raises(IntegrityError), transaction.atomic():
        SandboxRun.objects.create(
            investigation=run.investigation,
            run_number=1,
            attempt_number=1,
            kind=RunKind.BASELINE,
            archive="b.tar",
            check_command=[],
            install_commands=[],
        )


def test_execute_pending_runs_saves_results_and_deletes_archives(tmp_path: Path) -> None:
    name = write_archive(
        make_workspace(tmp_path), investigation_id=1, run_number=1, label="attempt-1"
    )
    run = queue_run(RunKind.PATCHED, name)
    executor = RecordingExecutor()
    execute_pending_runs(run.investigation_id, 1, 1, executor)
    run.refresh_from_db()
    assert run.status == RunStatus.FINISHED
    assert (run.phase, run.install_ok, run.exit_code, run.timed_out) == ("test", True, 0, False)
    assert run.junit == {"tests": 1, "failures": 0, "errors": 0, "skipped": 0}
    assert run.started_at and run.finished_at and run.duration_ms == 1500
    assert run.image
    assert executor.jobs[0].check == ["pytest", "-q"]
    assert not archive_path(name).exists()


def test_already_claimed_runs_are_not_run_twice(tmp_path: Path) -> None:
    name = write_archive(
        make_workspace(tmp_path), investigation_id=1, run_number=1, label="attempt-1"
    )
    run = queue_run(RunKind.PATCHED, name)
    executor = RecordingExecutor()
    execute_pending_runs(run.investigation_id, 1, 1, executor)
    execute_pending_runs(run.investigation_id, 1, 1, executor)  # duplicate task delivery
    assert len(executor.jobs) == 1


def test_missing_archive_is_an_error_not_a_crash() -> None:
    run = queue_run(RunKind.PATCHED, "inv-1-run-1/gone.tar")
    execute_pending_runs(run.investigation_id, 1, 1, RecordingExecutor())
    run.refresh_from_db()
    assert run.status == RunStatus.ERROR and "archive" in run.error


def test_executor_setup_errors_are_saved() -> None:
    result = SandboxResult(phase="setup", error="RuntimeError: docker daemon went away")
    name = "inv-1-run-1/attempt-1.tar"
    archive_path(name).parent.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    tarfile.open(fileobj=buf, mode="w").close()
    archive_path(name).write_bytes(buf.getvalue())
    run = queue_run(RunKind.PATCHED, name)
    execute_pending_runs(run.investigation_id, 1, 1, RecordingExecutor({"patched": result}))
    run.refresh_from_db()
    assert run.status == RunStatus.ERROR and "docker daemon" in run.error


def test_task_runs_then_resumes_the_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    name = write_archive(
        make_workspace(tmp_path), investigation_id=1, run_number=1, label="attempt-1"
    )
    run = queue_run(RunKind.PATCHED, name)
    executor = RecordingExecutor()
    resumed: list[int] = []
    monkeypatch.setattr(sandbox_tasks, "get_executor", lambda: executor)
    monkeypatch.setattr(sandbox_tasks, "resume_agent", lambda pk: resumed.append(pk))
    sandbox_tasks.run_validation.delay(run.investigation_id, 1, 1).get()
    assert len(executor.jobs) == 1 and resumed == [run.investigation_id]


def test_task_marks_runs_errored_when_docker_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = queue_run(RunKind.PATCHED, "inv-1-run-1/attempt-1.tar")
    resumed: list[int] = []

    def no_docker() -> Any:
        raise RuntimeError("Cannot connect to the Docker daemon")

    monkeypatch.setattr(sandbox_tasks, "get_executor", no_docker)
    monkeypatch.setattr(sandbox_tasks, "resume_agent", lambda pk: resumed.append(pk))
    sandbox_tasks.run_validation.delay(run.investigation_id, 1, 1).get()
    run.refresh_from_db()
    assert run.status == RunStatus.ERROR and "Docker" in run.error
    assert resumed == [run.investigation_id]  # the agent decides what an error means


RESULTS = [
    {
        "node_id": "tests/test_a.py::test_old",
        "outcome": "failed",
        "classname": "c",
        "duration": 0.1,
    },
    {"node_id": "tests/test_a.py::test_ok", "outcome": "passed", "classname": "c", "duration": 0.1},
]


def test_per_test_results_and_rerun_are_saved(tmp_path: Path) -> None:
    rerun = {"tests": ["tests/test_a.py::test_new"], "status": "ok", "results": []}
    result = SandboxResult(
        phase="test",
        install_ok=True,
        exit_code=1,
        junit={"tests": 2, "failures": 1, "errors": 0, "skipped": 0},
        report_status="ok",
        test_results=RESULTS,
        rerun=rerun,
    )
    name = write_archive(make_workspace(tmp_path), investigation_id=1, run_number=1, label="b")
    run = queue_run(RunKind.BASELINE, name)
    execute_pending_runs(run.investigation_id, 1, 1, RecordingExecutor({"baseline": result}))
    run.refresh_from_db()
    assert run.report_status == "ok" and run.test_results == RESULTS
    assert run.rerun_results == rerun


def test_missing_per_test_results_stay_null_not_empty(tmp_path: Path) -> None:
    name = write_archive(make_workspace(tmp_path), investigation_id=1, run_number=1, label="b")
    run = queue_run(RunKind.BASELINE, name)
    no_report = SandboxResult(phase="test", install_ok=True, exit_code=1, report_status="missing")
    execute_pending_runs(run.investigation_id, 1, 1, RecordingExecutor({"baseline": no_report}))
    run.refresh_from_db()
    assert run.test_results is None and run.report_status == "missing"


def test_patched_job_knows_the_baseline_failures(tmp_path: Path) -> None:
    ws = make_workspace(tmp_path)
    baseline = queue_run(
        RunKind.BASELINE, write_archive(ws, investigation_id=1, run_number=1, label="b")
    )
    inv = baseline.investigation
    patched = SandboxRun.objects.create(
        investigation=inv,
        proposed_fix=ProposedFixFactory(investigation=inv, attempt_number=1),
        run_number=1,
        attempt_number=1,
        kind=RunKind.PATCHED,
        archive=write_archive(ws, investigation_id=1, run_number=1, label="p"),
        check_command=["pytest", "-q"],
        install_commands=[],
    )
    failing_baseline = SandboxResult(
        phase="test", install_ok=True, exit_code=1, report_status="ok", test_results=RESULTS
    )
    executor = RecordingExecutor({"baseline": failing_baseline})
    execute_pending_runs(inv.pk, 1, 1, executor)
    jobs = {("baseline" if j.label.endswith("baseline") else "patched"): j for j in executor.jobs}
    assert jobs["baseline"].known_failures is None
    assert jobs["patched"].known_failures == ["tests/test_a.py::test_old"]
    assert patched.pk


@pytest.mark.parametrize(
    "baseline",
    [
        SandboxResult(phase="test", install_ok=True, exit_code=1, report_status="missing"),
        SandboxResult(
            phase="test", install_ok=True, exit_code=2, report_status="ok", test_results=RESULTS
        ),
        SandboxResult(
            phase="test",
            install_ok=True,
            exit_code=1,
            timed_out=True,
            report_status="ok",
            test_results=RESULTS,
        ),
    ],
)
def test_no_rerun_without_a_usable_baseline(tmp_path: Path, baseline: SandboxResult) -> None:
    ws = make_workspace(tmp_path)
    run = queue_run(
        RunKind.BASELINE, write_archive(ws, investigation_id=1, run_number=1, label="b")
    )
    SandboxRun.objects.create(
        investigation=run.investigation,
        run_number=1,
        attempt_number=1,
        kind=RunKind.PATCHED,
        archive=write_archive(ws, investigation_id=1, run_number=1, label="p"),
        check_command=["pytest", "-q"],
        install_commands=[],
    )
    executor = RecordingExecutor({"baseline": baseline})
    execute_pending_runs(run.investigation_id, 1, 1, executor)
    patched_job = next(j for j in executor.jobs if j.label.endswith("patched"))
    assert patched_job.known_failures is None
