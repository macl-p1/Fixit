"""Hand-off between the agent worker and the sandbox worker, and running queued checks.

The agent worker writes a tar of the (patched) workspace into SHARED_WORKSPACE_DIR, a volume
shared with the sandbox worker. The sandbox worker reads it, runs the check in a fresh
container, saves the result as a SandboxRun, and deletes the tar. No credentials cross over.
"""

import contextlib
import logging
import tarfile
from pathlib import Path, PurePosixPath
from typing import Protocol

from django.conf import settings
from django.utils import timezone

from apps.agent_service.redact import redact

from .executor import SandboxJob, SandboxResult
from .models import RESULT_FIELDS, RunKind, RunStatus, SandboxRun

logger = logging.getLogger(__name__)


class Executor(Protocol):
    def run(self, job: SandboxJob) -> SandboxResult: ...


def run_time_limit() -> int:
    """Seconds one run may take: install + check + the isolated re-run of new failures
    (capped) + slack. The Celery task limit and the job API's lease deadline both use it."""
    install, test = int(settings.SANDBOX_INSTALL_TIMEOUT), int(settings.SANDBOX_TEST_TIMEOUT)
    return install + test + min(test, 300) + 120


def shared_dir() -> Path:
    return Path(settings.SHARED_WORKSPACE_DIR)


def archive_path(name: str) -> Path:
    pure = PurePosixPath(name)
    if not name or pure.is_absolute() or ".." in pure.parts:
        raise ValueError(f"unsafe archive name: {name!r}")
    return shared_dir() / pure


def write_archive(root: Path, *, investigation_id: int, run_number: int, label: str) -> str:
    """Tar a workspace (regular files only, relative paths) into the shared folder."""
    name = f"inv-{investigation_id}-run-{run_number}/{label}.tar"
    target = archive_path(name)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    with tarfile.open(tmp, "w") as tar:
        for path in sorted(root.rglob("*")):
            if path.is_file() and not path.is_symlink():
                tar.add(path, arcname=path.relative_to(root).as_posix(), recursive=False)
    tmp.replace(target)  # atomic: the sandbox never sees a half-written archive
    from .handoff import LocalStorage, get_storage

    storage = get_storage()
    if not isinstance(storage, LocalStorage):  # S3: upload, then drop the local copy
        try:
            storage.put(name, target)
        finally:
            target.unlink(missing_ok=True)
    return name


def delete_archive(name: str) -> None:
    from .handoff import get_storage

    with contextlib.suppress(ValueError):  # an unsafe name was never written
        get_storage().delete(name)


def _save(run: SandboxRun, result: SandboxResult) -> None:
    run.phase = result.phase
    run.install_ok = result.install_ok
    run.exit_code = result.exit_code
    run.timed_out = result.timed_out
    run.output_tail = result.output
    run.junit = result.junit
    run.report_status = result.report_status
    run.test_results = result.test_results
    run.rerun_results = result.rerun
    run.error = redact(result.error)
    run.duration_ms = result.duration_ms
    run.status = RunStatus.ERROR if result.phase == "setup" and result.error else RunStatus.FINISHED
    run.finished_at = timezone.now()
    run.save(update_fields=RESULT_FIELDS)


def execute_pending_runs(
    investigation_id: int, run_number: int, attempt: int, executor: Executor
) -> list[SandboxRun]:
    """Run every queued check for this attempt (baseline first). Safe to call twice."""
    runs = SandboxRun.objects.filter(
        investigation_id=investigation_id, run_number=run_number, attempt_number=attempt
    ).order_by("kind")  # "baseline" < "patched"
    done: list[SandboxRun] = []
    for run in runs:
        claimed = SandboxRun.objects.filter(pk=run.pk, status=RunStatus.QUEUED).update(
            status=RunStatus.RUNNING, started_at=timezone.now(), image=settings.SANDBOX_IMAGE
        )
        if not claimed:
            continue  # finished already, or another delivery has it
        run.refresh_from_db()
        try:
            data = archive_path(run.archive).read_bytes()
        except (OSError, ValueError) as exc:
            _save(run, SandboxResult(phase="setup", error=f"workspace archive unavailable: {exc}"))
            done.append(run)
            continue
        job = SandboxJob(
            archive=data,
            check=list(run.check_command),
            install=[list(c) for c in run.install_commands],
            label=f"inv-{investigation_id}-run-{run_number}-attempt-{attempt}-{run.kind}",
            known_failures=(
                baseline_failures(investigation_id, run_number)
                if run.kind == RunKind.PATCHED
                else None
            ),
        )
        try:
            _save(run, executor.run(job))
        finally:
            delete_archive(run.archive)
        done.append(run)
        if run.kind == RunKind.BASELINE and run.exit_code == 0 and run.install_ok:
            logger.info(
                "baseline passed for investigation %s; failure not reproducible", investigation_id
            )
    return done


def baseline_failures(investigation_id: int, run_number: int) -> list[str] | None:
    """What failed without the patch, if the baseline is good enough to compare against: it
    finished, installed, didn't time out, exited 1 (tests ran and some failed) and has a usable
    per-test report. Otherwise None, and nothing is re-run."""
    baseline = (
        SandboxRun.objects.filter(
            investigation_id=investigation_id,
            run_number=run_number,
            kind=RunKind.BASELINE,
            status=RunStatus.FINISHED,
        )
        .order_by("-attempt_number")  # the latest baseline (a stale one may be re-run)
        .first()
    )
    if baseline is None or not baseline.install_ok or baseline.timed_out or baseline.exit_code != 1:
        return None
    return baseline.failing_node_ids()


def mark_unrun_as_error(investigation_id: int, run_number: int, attempt: int, error: str) -> None:
    SandboxRun.objects.filter(
        investigation_id=investigation_id,
        run_number=run_number,
        attempt_number=attempt,
        status__in=[RunStatus.QUEUED, RunStatus.RUNNING],
    ).update(status=RunStatus.ERROR, error=redact(error)[:500], finished_at=timezone.now())
