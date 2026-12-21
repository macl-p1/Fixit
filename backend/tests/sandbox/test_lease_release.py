"""M2 and L2: handing a leased run back to the queue without spending a claim.

M2: a runner that is stopping (SIGTERM) releases its own leases through
``/api/internal/sandbox/release/``. Only the key holding the lease, with that exact lease, can
release it; a released lease is dead for heartbeats and results; the run goes back to the queue
with its claim count restored, and its archive stays for the next runner.

L2: revoking a runner key releases every lease that key holds, the same way, at once.
"""

from datetime import timedelta
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from django.core.management import call_command
from django.utils import timezone

from apps.sandbox_service import leases
from apps.sandbox_service.executor import SandboxResult
from apps.sandbox_service.models import RunKind, RunStatus, SandboxRun, SandboxRunnerKey
from apps.sandbox_service.result_schema import result_payload
from apps.sandbox_service.runner_auth import create_runner_key
from apps.sandbox_service.services import archive_path
from tests.sandbox.test_runner_api import CLAIM, HEARTBEAT, queue, runner, runner_settings

__all__ = ["runner_settings"]  # the autouse fixture from the API tests applies here too

pytestmark = pytest.mark.django_db
RELEASE = "/api/internal/sandbox/release/"
RESULT = "/api/internal/sandbox/result/"
GOOD_RESULT = result_payload(
    SandboxResult(
        phase="test",
        install_ok=True,
        exit_code=0,
        output="1 passed",
        junit={"tests": 1, "failures": 0, "errors": 0, "skipped": 0},
        report_status="ok",
        test_results=[{"node_id": "test_x.py::test_x", "outcome": "passed"}],
        duration_ms=5,
    )
)


@pytest.fixture
def key() -> tuple[SandboxRunnerKey, str]:
    return create_runner_key("host-a")


@pytest.fixture
def other() -> tuple[SandboxRunnerKey, str]:
    return create_runner_key("host-b")


def claimed(tmp_path: Path, token: str) -> tuple[SandboxRun, dict[str, Any]]:
    run = queue(tmp_path, RunKind.BASELINE)
    response = runner(token).post(CLAIM)
    assert response.status_code == 200, response.content
    run.refresh_from_db()
    return run, response.json()


def release(token: str, run_id: int, lease: str) -> Any:
    return runner(token).post(RELEASE, {"run_id": run_id, "lease": lease}, format="json")


# --- M2: the release endpoint --------------------------------------------------------------------


def test_the_holder_releases_and_the_run_is_queued_without_spending_a_claim(
    tmp_path: Path, key: Any, other: Any
) -> None:
    run, job = claimed(tmp_path, key[1])
    assert run.claim_count == 1
    assert release(key[1], run.pk, job["lease"]).status_code == 204
    run.refresh_from_db()
    assert run.status == RunStatus.QUEUED
    assert run.claim_count == 0
    assert (run.leased_by, run.lease_hash, run.lease_expires_at, run.started_at) == (
        None,
        "",
        None,
        None,
    )
    assert archive_path(run.archive).exists()  # the next runner needs it
    again = runner(other[1]).post(CLAIM)
    assert again.status_code == 200 and again.json()["run_id"] == run.pk


def test_a_released_lease_is_dead(tmp_path: Path, key: Any) -> None:
    run, job = claimed(tmp_path, key[1])
    assert release(key[1], run.pk, job["lease"]).status_code == 204
    assert release(key[1], run.pk, job["lease"]).status_code == 409  # not twice
    beat = runner(key[1]).post(HEARTBEAT, {"run_id": run.pk, "lease": job["lease"]}, format="json")
    assert beat.status_code == 409
    posted = runner(key[1]).post(
        RESULT, {"run_id": run.pk, "lease": job["lease"], "result": GOOD_RESULT}, format="json"
    )
    assert posted.status_code == 409


def test_another_runner_cannot_release_it(tmp_path: Path, key: Any, other: Any) -> None:
    run, job = claimed(tmp_path, key[1])
    assert release(other[1], run.pk, job["lease"]).status_code == 409
    run.refresh_from_db()
    assert run.status == RunStatus.RUNNING and run.leased_by == key[0]


@pytest.mark.parametrize("lease", ["x" * 43, ""])
def test_the_wrong_lease_cannot_release_it(tmp_path: Path, key: Any, lease: str) -> None:
    run, _ = claimed(tmp_path, key[1])
    assert release(key[1], run.pk, lease).status_code in (400, 409)
    run.refresh_from_db()
    assert run.status == RunStatus.RUNNING


def test_an_expired_lease_cannot_be_released(tmp_path: Path, key: Any) -> None:
    run, job = claimed(tmp_path, key[1])
    SandboxRun.objects.filter(pk=run.pk).update(
        lease_expires_at=timezone.now() - timedelta(seconds=1)
    )
    assert release(key[1], run.pk, job["lease"]).status_code == 410
    run.refresh_from_db()
    assert run.status == RunStatus.RUNNING and run.claim_count == 1  # expiry handles it


def test_a_finished_run_cannot_be_released(tmp_path: Path, key: Any) -> None:
    run, job = claimed(tmp_path, key[1])
    posted = runner(key[1]).post(
        RESULT, {"run_id": run.pk, "lease": job["lease"], "result": GOOD_RESULT}, format="json"
    )
    assert posted.status_code == 200, posted.content
    assert release(key[1], run.pk, job["lease"]).status_code == 409
    run.refresh_from_db()
    assert run.status == RunStatus.FINISHED


def test_release_needs_a_runner_key(tmp_path: Path, key: Any) -> None:
    run, job = claimed(tmp_path, key[1])
    assert release("nope.nope", run.pk, job["lease"]).status_code == 401
    assert runner(None).post(RELEASE, {"run_id": run.pk, "lease": job["lease"]}).status_code == 401


def test_released_claims_do_not_count_but_lost_hosts_still_do(tmp_path: Path, key: Any) -> None:
    run, job = claimed(tmp_path, key[1])
    release(key[1], run.pk, job["lease"])
    for _ in range(2):  # two real losses after the release still end the run
        assert runner(key[1]).post(CLAIM).status_code == 200
        SandboxRun.objects.filter(pk=run.pk).update(
            lease_expires_at=timezone.now() - timedelta(seconds=1)
        )
        leases.release_expired_leases()
    run.refresh_from_db()
    assert run.status == RunStatus.ERROR and run.error == leases.HOST_LOST


# --- L2: revoking a key releases its leases -----------------------------------------------------


def revoke(key_id: str) -> str:
    out = StringIO()
    call_command("runner_key", "revoke", key_id, stdout=out)
    return out.getvalue()


def test_revoking_a_key_releases_its_leases_at_once(tmp_path: Path, key: Any, other: Any) -> None:
    mine, job = claimed(tmp_path, key[1])
    theirs, _ = claimed(tmp_path, other[1])
    message = revoke(key[0].key_id)
    assert "1 lease" in message
    mine.refresh_from_db()
    theirs.refresh_from_db()
    assert mine.status == RunStatus.QUEUED and mine.claim_count == 0 and mine.leased_by is None
    assert archive_path(mine.archive).exists()
    assert theirs.status == RunStatus.RUNNING and theirs.leased_by == other[0]  # untouched
    # The revoked key can do nothing at all any more.
    assert runner(key[1]).post(CLAIM).status_code == 401
    beat = runner(key[1]).post(HEARTBEAT, {"run_id": mine.pk, "lease": job["lease"]}, format="json")
    assert beat.status_code == 401
    assert release(key[1], mine.pk, job["lease"]).status_code == 401
    posted = runner(key[1]).post(
        RESULT, {"run_id": mine.pk, "lease": job["lease"], "result": GOOD_RESULT}, format="json"
    )
    assert posted.status_code == 401


def test_a_released_run_is_picked_up_by_another_runner(
    tmp_path: Path, key: Any, other: Any
) -> None:
    run, _ = claimed(tmp_path, key[1])
    revoke(key[0].key_id)
    job = runner(other[1]).post(CLAIM)
    assert job.status_code == 200 and job.json()["run_id"] == run.pk
    posted = runner(other[1]).post(
        RESULT,
        {"run_id": run.pk, "lease": job.json()["lease"], "result": GOOD_RESULT},
        format="json",
    )
    assert posted.status_code == 200
    run.refresh_from_db()
    assert run.status == RunStatus.FINISHED and run.claim_count == 1


def test_revoking_a_key_with_no_leases(key: Any) -> None:
    assert "0 leases" in revoke(key[0].key_id)
