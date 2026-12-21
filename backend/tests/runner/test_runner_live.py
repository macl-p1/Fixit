"""Phase 6.3 S4, end to end: the real runner (urllib API client and downloader, the real
loop) against the app served over HTTP by a live test server. Only the executor is fake, so
no Docker is needed. Also: a runner killed mid-run loses its lease; the run is re-queued once
and finished by another runner, and a second loss ends it as "sandbox host lost".
"""

import io
import tarfile
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.sandbox_service import leases
from apps.sandbox_service.executor import SandboxJob, SandboxResult
from apps.sandbox_service.models import RunKind, RunStatus, SandboxRun
from apps.sandbox_service.runner_auth import create_runner_key
from apps.sandbox_service.services import write_archive
from sandbox_runner.api import RunnerApi
from sandbox_runner.config import RunnerConfig
from sandbox_runner.runner import Runner
from tests.factories import InvestigationFactory

pytestmark = pytest.mark.django_db(transaction=True)

PASSED = SandboxResult(
    phase="test",
    install_ok=True,
    exit_code=0,
    output="1 passed",
    junit={"tests": 1, "failures": 0, "errors": 0, "skipped": 0},
    report_status="ok",
    test_results=[{"node_id": "test_x.py::test_x", "outcome": "passed", "classname": "test_x"}],
    duration_ms=10,
)


class Exec:
    def __init__(self) -> None:
        self.jobs: list[SandboxJob] = []

    def run(self, job: SandboxJob) -> SandboxResult:
        self.jobs.append(job)
        return PASSED


@pytest.fixture(autouse=True)
def runner_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(leases, "resume_agent", lambda _id: None)
    with override_settings(
        SHARED_WORKSPACE_DIR=str(tmp_path / "shared"),
        SANDBOX_DISPATCH="runner",
        SANDBOX_RUNNER_CONCURRENCY=1,
        SANDBOX_LEASE_SECONDS=300,
        SANDBOX_ARCHIVE_BASE_URL="",
    ):
        yield


def queue(tmp_path: Path) -> SandboxRun:
    inv = InvestigationFactory()
    root = tmp_path / f"ws-{inv.pk}"
    root.mkdir(parents=True)
    (root / "test_x.py").write_text("def test_x():\n    assert True\n")
    archive = write_archive(root, investigation_id=inv.pk, run_number=1, label="baseline")
    return SandboxRun.objects.create(
        investigation=inv,
        run_number=1,
        attempt_number=1,
        kind=RunKind.BASELINE,
        archive=archive,
        check_command=["pytest", "-q"],
    )


def make_runner(live_server: Any, executor: Any = None) -> Runner:
    _, key = create_runner_key("live")
    config = RunnerConfig(
        api_url=live_server.url,
        key=key,
        archive_origins=(live_server.url,),
        poll_seconds=0.05,
        max_backoff_seconds=0.2,
        heartbeat_seconds=5,
        post_retry_seconds=5,
        allow_http=True,
    )
    return Runner(
        config, RunnerApi(live_server.url, key, timeout=10), executor or Exec(), docker=None
    )


def expire(run: SandboxRun) -> None:
    SandboxRun.objects.filter(pk=run.pk).update(
        lease_expires_at=timezone.now() - timedelta(seconds=1)
    )


def test_runner_runs_a_job_end_to_end(live_server: Any, tmp_path: Path) -> None:
    run = queue(tmp_path)
    executor = Exec()
    runner = make_runner(live_server, executor)
    assert runner.poll_once() is True
    assert runner.poll_once() is False
    run.refresh_from_db()
    assert run.status == RunStatus.FINISHED and run.exit_code == 0
    assert run.report_status == "ok" and run.failing_node_ids() == []
    assert run.lease_hash == ""
    with tarfile.open(fileobj=io.BytesIO(executor.jobs[0].archive)) as tar:
        assert tar.getnames() == ["test_x.py"]
    assert executor.jobs[0].label.endswith("-baseline")
    assert not (tmp_path / "shared" / run.archive).exists()


def test_killed_runner_is_recovered_once(live_server: Any, tmp_path: Path) -> None:
    run = queue(tmp_path)
    crashed = make_runner(live_server)
    assert crashed.api.claim() is not None  # claimed, then the process "dies"
    expire(run)

    survivor = make_runner(live_server)
    assert survivor.poll_once() is True
    run.refresh_from_db()
    assert run.status == RunStatus.FINISHED and run.claim_count == 2


def test_lost_twice_ends_as_host_lost(live_server: Any, tmp_path: Path) -> None:
    run = queue(tmp_path)
    for _ in range(2):
        assert make_runner(live_server).api.claim() is not None
        expire(run)
    late = make_runner(live_server)
    assert late.poll_once() is False
    run.refresh_from_db()
    assert run.status == RunStatus.ERROR and run.error == "sandbox host lost"


def test_tampered_archive_is_reported_not_run(live_server: Any, tmp_path: Path) -> None:
    run = queue(tmp_path)
    executor = Exec()
    runner = make_runner(live_server, executor)
    original = runner.api.claim
    path = tmp_path / "shared" / run.archive

    def claim_then_tamper() -> Any:
        c = original()
        path.write_bytes(path.read_bytes().replace(b"assert True", b"assert 1 > 0"))
        return c

    runner.api.claim = claim_then_tamper  # type: ignore[method-assign]
    assert runner.poll_once() is True
    run.refresh_from_db()
    assert executor.jobs == []
    assert run.status == RunStatus.ERROR
    assert run.error.startswith("archive download failed")


def test_revoked_key_stops_claiming(live_server: Any, tmp_path: Path) -> None:
    queue(tmp_path)
    runner = make_runner(live_server)
    from apps.sandbox_service.models import SandboxRunnerKey

    SandboxRunnerKey.objects.update(revoked_at=timezone.now())
    from sandbox_runner.api import ApiError

    with pytest.raises(ApiError, match="401"):
        runner.poll_once()
