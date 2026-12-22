"""Phase 6.3 S1: the sandbox job API (claim + heartbeat) and runner authentication.

The runner on the sandbox host pulls work over HTTPS. These tests cover who may call the API,
which run a claim hands out (oldest first, never a patched run before its baseline), what the
claim carries (today's SandboxJob fields), leases and their expiry, and, on PostgreSQL, that
two concurrent claims never get the same run.
"""

import hashlib
import io
import tarfile
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from django.db import close_old_connections, connection, transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.sandbox_service import leases
from apps.sandbox_service.models import RunKind, RunStatus, SandboxRun, SandboxRunnerKey
from apps.sandbox_service.runner_auth import create_runner_key
from apps.sandbox_service.services import write_archive
from tests.factories import InvestigationFactory, ProposedFixFactory, UserFactory

pytestmark = pytest.mark.django_db

CLAIM = "/api/internal/sandbox/claim/"
HEARTBEAT = "/api/internal/sandbox/heartbeat/"
CLAIM_FIELDS = {
    "run_id",
    "lease",
    "lease_expires_at",
    "label",
    "check",
    "install",
    "known_failures",
    "env",
    "workdir",
    "archive_url",
    "archive_sha256",
    "archive_size_bytes",
}


@pytest.fixture(autouse=True)
def runner_settings(tmp_path: Path) -> Any:
    with override_settings(
        SHARED_WORKSPACE_DIR=str(tmp_path / "shared"),
        SANDBOX_RUNNER_CONCURRENCY=1,
        SANDBOX_LEASE_SECONDS=300,
    ):
        yield


@pytest.fixture
def key() -> tuple[SandboxRunnerKey, str]:
    return create_runner_key("test-host")


def runner(token: str | None) -> APIClient:
    client = APIClient(enforce_csrf_checks=True)
    if token is not None:
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


def _workspace(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    (root / "test_x.py").write_text("def test_x():\n    assert True\n")
    return root


def queue(
    tmp_path: Path,
    kind: RunKind,
    *,
    inv: Any = None,
    attempt: int = 1,
    status: RunStatus = RunStatus.QUEUED,
    **fields: Any,
) -> SandboxRun:
    inv = inv or InvestigationFactory()
    archive = write_archive(
        _workspace(tmp_path, f"ws-{inv.pk}-{attempt}-{kind}"),
        investigation_id=inv.pk,
        run_number=inv.run_number,
        label=f"attempt-{attempt}-{kind}",
    )
    fix = (
        ProposedFixFactory(investigation=inv, attempt_number=attempt)
        if kind == RunKind.PATCHED
        else None
    )
    return SandboxRun.objects.create(
        investigation=inv,
        proposed_fix=fix,
        run_number=inv.run_number,
        attempt_number=attempt,
        kind=kind,
        status=status,
        archive=archive,
        check_command=["pytest", "-q"],
        install_commands=[["pip", "install", "-e", "."]],
        **fields,
    )


def finished_baseline(tmp_path: Path, inv: Any, failing: list[str], attempt: int = 1) -> SandboxRun:
    return queue(
        tmp_path,
        RunKind.BASELINE,
        inv=inv,
        attempt=attempt,
        status=RunStatus.FINISHED,
        install_ok=True,
        exit_code=1,
        report_status="ok",
        test_results=[{"node_id": n, "outcome": "failed"} for n in failing]
        + [{"node_id": "tests/test_ok.py::test_ok", "outcome": "passed"}],
    )


# --- authentication -----------------------------------------------------------------------


class TestRunnerAuth:
    def test_missing_credential_is_401(self) -> None:
        assert runner(None).post(CLAIM).status_code == 401

    @pytest.mark.parametrize(
        "token",
        [
            "nonsense",
            "abc.def",  # unknown key id
            "",
            ".",
        ],
    )
    def test_malformed_or_unknown_credential_is_401(self, token: str) -> None:
        assert runner(token).post(CLAIM).status_code == 401

    def test_wrong_secret_is_401(self, key: tuple[SandboxRunnerKey, str]) -> None:
        row, _ = key
        assert runner(f"{row.key_id}.{'x' * 43}").post(CLAIM).status_code == 401

    def test_basic_scheme_is_401(self, key: tuple[SandboxRunnerKey, str]) -> None:
        _, token = key
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Basic {token}")
        assert client.post(CLAIM).status_code == 401

    def test_revoked_key_is_401(self, key: tuple[SandboxRunnerKey, str]) -> None:
        row, token = key
        row.revoked_at = timezone.now()
        row.save()
        assert runner(token).post(CLAIM).status_code == 401

    def test_valid_key_works_without_csrf_and_records_use(
        self, key: tuple[SandboxRunnerKey, str]
    ) -> None:
        row, token = key
        assert row.last_used_at is None
        assert runner(token).post(CLAIM).status_code == 204  # nothing queued
        row.refresh_from_db()
        assert row.last_used_at is not None

    def test_session_cookie_is_ignored(self, tmp_path: Path) -> None:
        queue(tmp_path, RunKind.BASELINE)
        client = APIClient()
        client.force_login(UserFactory(is_staff=True, is_superuser=True))
        assert client.post(CLAIM).status_code == 401
        assert SandboxRun.objects.get().status == RunStatus.QUEUED

    def test_only_a_hash_of_the_secret_is_stored(self, key: tuple[SandboxRunnerKey, str]) -> None:
        row, token = key
        key_id, secret = token.split(".", 1)
        assert row.key_id == key_id
        assert secret not in row.secret_hash
        assert row.secret_hash == hashlib.sha256(secret.encode()).hexdigest()
        assert len(secret) >= 43  # 256 bits, url-safe base64

    def test_not_in_the_public_schema(self, key: tuple[SandboxRunnerKey, str]) -> None:
        client = APIClient()
        client.force_login(UserFactory())
        schema = client.get("/api/schema/").content.decode()
        assert "/api/internal/" not in schema

    def test_get_is_not_allowed(self, key: tuple[SandboxRunnerKey, str]) -> None:
        _, token = key
        assert runner(token).get(CLAIM).status_code == 405


# --- claim ---------------------------------------------------------------------------------


class TestClaim:
    def test_nothing_queued_is_204(self, key: tuple[SandboxRunnerKey, str]) -> None:
        assert runner(key[1]).post(CLAIM).status_code == 204

    def test_claim_carries_exactly_the_job_fields(
        self, tmp_path: Path, key: tuple[SandboxRunnerKey, str]
    ) -> None:
        _, token = key
        run = queue(tmp_path, RunKind.BASELINE)
        resp = runner(token).post(CLAIM)
        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == CLAIM_FIELDS
        assert body["run_id"] == run.pk
        assert body["check"] == ["pytest", "-q"]
        assert body["install"] == [["pip", "install", "-e", "."]]
        assert body["known_failures"] is None
        assert body["env"] == {}
        assert body["workdir"] == ""
        inv = run.investigation
        assert body["label"] == f"inv-{inv.pk}-run-{inv.run_number}-attempt-1-baseline"
        data = (tmp_path / "shared" / run.archive).read_bytes()
        assert body["archive_sha256"] == hashlib.sha256(data).hexdigest()
        assert body["archive_size_bytes"] == len(data)
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            assert tar.getnames() == ["test_x.py"]

    def test_claim_marks_the_run_leased(
        self, tmp_path: Path, key: tuple[SandboxRunnerKey, str]
    ) -> None:
        row, token = key
        run = queue(tmp_path, RunKind.BASELINE)
        before = timezone.now()
        lease = runner(token).post(CLAIM).json()["lease"]
        run.refresh_from_db()
        assert run.status == RunStatus.RUNNING
        assert run.leased_by == row
        assert run.claim_count == 1
        assert run.started_at is not None and run.started_at >= before
        assert run.lease_hash == hashlib.sha256(lease.encode()).hexdigest()
        assert lease not in run.lease_hash
        assert run.lease_expires_at is not None
        assert run.lease_expires_at - before >= timedelta(seconds=299)
        assert run.archive_sha256 and run.archive_size

    def test_oldest_queued_run_first(
        self, tmp_path: Path, key: tuple[SandboxRunnerKey, str]
    ) -> None:
        first = queue(tmp_path, RunKind.BASELINE)
        queue(tmp_path, RunKind.BASELINE)
        assert runner(key[1]).post(CLAIM).json()["run_id"] == first.pk

    def test_patched_waits_for_its_baseline(self, tmp_path: Path) -> None:
        inv = InvestigationFactory()
        patched = queue(tmp_path, RunKind.PATCHED, inv=inv)  # created first, so oldest
        baseline = queue(tmp_path, RunKind.BASELINE, inv=inv)
        _, a = create_runner_key("a")
        _, b = create_runner_key("b")
        assert runner(a).post(CLAIM).json()["run_id"] == baseline.pk
        # The baseline is running: the patched run still isn't handed out.
        assert runner(b).post(CLAIM).status_code == 204
        SandboxRun.objects.filter(pk=baseline.pk).update(
            status=RunStatus.FINISHED,
            install_ok=True,
            exit_code=1,
            report_status="ok",
            test_results=[{"node_id": "tests/test_a.py::test_a", "outcome": "failed"}],
        )
        body = runner(b).post(CLAIM).json()
        assert body["run_id"] == patched.pk
        assert body["known_failures"] == ["tests/test_a.py::test_a"]

    def test_baseline_error_still_releases_patched(self, tmp_path: Path) -> None:
        inv = InvestigationFactory()
        queue(tmp_path, RunKind.BASELINE, inv=inv, status=RunStatus.ERROR, error="boom")
        patched = queue(tmp_path, RunKind.PATCHED, inv=inv)
        _, token = create_runner_key("a")
        body = runner(token).post(CLAIM).json()
        assert body["run_id"] == patched.pk
        assert body["known_failures"] is None  # no usable baseline: no re-run

    def test_later_attempt_uses_the_earlier_baseline(self, tmp_path: Path) -> None:
        inv = InvestigationFactory()
        finished_baseline(tmp_path, inv, ["tests/test_a.py::test_a"], attempt=1)
        patched = queue(tmp_path, RunKind.PATCHED, inv=inv, attempt=2)
        _, token = create_runner_key("a")
        body = runner(token).post(CLAIM).json()
        assert body["run_id"] == patched.pk
        assert body["known_failures"] == ["tests/test_a.py::test_a"]

    def test_patched_of_another_investigation_is_not_blocked(self, tmp_path: Path) -> None:
        queue(tmp_path, RunKind.BASELINE, status=RunStatus.RUNNING)  # someone else's
        patched = queue(tmp_path, RunKind.PATCHED)
        _, token = create_runner_key("a")
        assert runner(token).post(CLAIM).json()["run_id"] == patched.pk

    def test_missing_archive_errors_that_run_and_moves_on(
        self, tmp_path: Path, key: tuple[SandboxRunnerKey, str]
    ) -> None:
        broken = queue(tmp_path, RunKind.BASELINE)
        (tmp_path / "shared" / broken.archive).unlink()
        good = queue(tmp_path, RunKind.BASELINE)
        assert runner(key[1]).post(CLAIM).json()["run_id"] == good.pk
        broken.refresh_from_db()
        assert broken.status == RunStatus.ERROR
        assert "archive unavailable" in broken.error
        assert broken.lease_hash == ""

    def test_one_active_lease_per_key(self, tmp_path: Path) -> None:
        queue(tmp_path, RunKind.BASELINE)
        second = queue(tmp_path, RunKind.BASELINE)
        _, a = create_runner_key("a")
        _, b = create_runner_key("b")
        assert runner(a).post(CLAIM).status_code == 200
        assert runner(a).post(CLAIM).status_code == 204
        assert runner(b).post(CLAIM).json()["run_id"] == second.pk

    def test_concurrency_setting_allows_more(self, tmp_path: Path) -> None:
        queue(tmp_path, RunKind.BASELINE)
        queue(tmp_path, RunKind.BASELINE)
        _, a = create_runner_key("a")
        with override_settings(SANDBOX_RUNNER_CONCURRENCY=2):
            assert runner(a).post(CLAIM).status_code == 200
            assert runner(a).post(CLAIM).status_code == 200

    def test_runs_taken_by_the_celery_worker_are_left_alone(
        self, tmp_path: Path, key: tuple[SandboxRunnerKey, str]
    ) -> None:
        old = timezone.now() - timedelta(hours=2)
        celery_run = queue(tmp_path, RunKind.BASELINE, status=RunStatus.RUNNING, started_at=old)
        assert runner(key[1]).post(CLAIM).status_code == 204
        celery_run.refresh_from_db()
        assert celery_run.status == RunStatus.RUNNING
        assert celery_run.claim_count == 0

    def test_claim_body_is_ignored_and_capped(self, key: tuple[SandboxRunnerKey, str]) -> None:
        resp = runner(key[1]).post(CLAIM, data="x" * 20000, content_type="application/json")
        assert resp.status_code == 413


# --- lease expiry --------------------------------------------------------------------------


class TestLeaseExpiry:
    def _expire(self, run: SandboxRun) -> None:
        SandboxRun.objects.filter(pk=run.pk).update(
            lease_expires_at=timezone.now() - timedelta(seconds=1)
        )

    def test_expired_lease_is_requeued_once_then_errors(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        resumed: list[int] = []
        monkeypatch.setattr(leases, "resume_agent", resumed.append)
        run = queue(tmp_path, RunKind.BASELINE)
        _, a = create_runner_key("a")
        _, b = create_runner_key("b")
        first = runner(a).post(CLAIM).json()["lease"]
        self._expire(run)

        # Another host picks it up again (second and last claim), with a new lease.
        second = runner(b).post(CLAIM).json()
        assert second["run_id"] == run.pk
        assert second["lease"] != first
        run.refresh_from_db()
        assert run.claim_count == 2
        assert resumed == []

        self._expire(run)
        with django_capture_on_commit_callbacks(execute=True):
            assert runner(a).post(CLAIM).status_code == 204
        run.refresh_from_db()
        assert run.status == RunStatus.ERROR
        assert run.error == "sandbox host lost"
        assert run.lease_hash == ""
        assert run.finished_at is not None
        assert not (tmp_path / "shared" / run.archive).exists()
        assert resumed == [run.investigation_id]

    def test_expire_leases_is_callable_on_its_own(self, tmp_path: Path) -> None:
        run = queue(tmp_path, RunKind.BASELINE)
        row, _ = create_runner_key("a")
        leases.claim_next(row)
        self._expire(run)
        assert leases.release_expired_leases() == 1
        run.refresh_from_db()
        assert run.status == RunStatus.QUEUED
        assert run.leased_by is None
        assert run.lease_hash == ""
        assert run.lease_expires_at is None
        assert run.started_at is None


# --- heartbeat -----------------------------------------------------------------------------


class TestHeartbeat:
    def _claimed(self, tmp_path: Path) -> tuple[SandboxRun, str, str]:
        run = queue(tmp_path, RunKind.BASELINE)
        _, token = create_runner_key("a")
        lease = runner(token).post(CLAIM).json()["lease"]
        return run, token, lease

    def test_extends_the_lease(self, tmp_path: Path) -> None:
        run, token, lease = self._claimed(tmp_path)
        SandboxRun.objects.filter(pk=run.pk).update(
            lease_expires_at=timezone.now() + timedelta(seconds=5)
        )
        resp = runner(token).post(HEARTBEAT, {"run_id": run.pk, "lease": lease}, format="json")
        assert resp.status_code == 200
        run.refresh_from_db()
        assert run.lease_expires_at - timezone.now() > timedelta(seconds=290)
        assert set(resp.json()) == {"lease_expires_at"}

    def test_never_beyond_the_run_deadline(self, tmp_path: Path) -> None:
        run, token, lease = self._claimed(tmp_path)
        deadline = leases.run_deadline_seconds()
        started = timezone.now() - timedelta(seconds=deadline - 10)
        SandboxRun.objects.filter(pk=run.pk).update(started_at=started)
        assert (
            runner(token).post(HEARTBEAT, {"run_id": run.pk, "lease": lease}, format="json")
        ).status_code == 200
        run.refresh_from_db()
        assert run.lease_expires_at <= started + timedelta(seconds=deadline)

    def test_wrong_lease_is_409(self, tmp_path: Path) -> None:
        run, token, _ = self._claimed(tmp_path)
        resp = runner(token).post(HEARTBEAT, {"run_id": run.pk, "lease": "x" * 43}, format="json")
        assert resp.status_code == 409

    def test_another_keys_run_is_409(self, tmp_path: Path) -> None:
        run, _, lease = self._claimed(tmp_path)
        _, other = create_runner_key("b")
        resp = runner(other).post(HEARTBEAT, {"run_id": run.pk, "lease": lease}, format="json")
        assert resp.status_code == 409

    def test_unknown_run_is_409(self, tmp_path: Path) -> None:
        _, token, lease = self._claimed(tmp_path)
        resp = runner(token).post(HEARTBEAT, {"run_id": 999999, "lease": lease}, format="json")
        assert resp.status_code == 409

    def test_expired_lease_is_410(self, tmp_path: Path) -> None:
        run, token, lease = self._claimed(tmp_path)
        SandboxRun.objects.filter(pk=run.pk).update(
            lease_expires_at=timezone.now() - timedelta(seconds=1)
        )
        resp = runner(token).post(HEARTBEAT, {"run_id": run.pk, "lease": lease}, format="json")
        assert resp.status_code == 410

    def test_finished_run_is_409(self, tmp_path: Path) -> None:
        run, token, lease = self._claimed(tmp_path)
        SandboxRun.objects.filter(pk=run.pk).update(status=RunStatus.FINISHED)
        resp = runner(token).post(HEARTBEAT, {"run_id": run.pk, "lease": lease}, format="json")
        assert resp.status_code == 409

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"run_id": "x", "lease": "y"},
            {"run_id": 1},
            {"lease": "y"},
            {"run_id": 1, "lease": ""},
        ],
    )
    def test_malformed_body_is_400(self, tmp_path: Path, body: dict[str, Any]) -> None:
        _, token, _ = self._claimed(tmp_path)
        assert runner(token).post(HEARTBEAT, body, format="json").status_code == 400

    def test_needs_the_runner_credential(self, tmp_path: Path) -> None:
        run, _, lease = self._claimed(tmp_path)
        resp = runner(None).post(HEARTBEAT, {"run_id": run.pk, "lease": lease}, format="json")
        assert resp.status_code == 401


# --- concurrency (PostgreSQL only: SQLite has no row locks) ---------------------------------

postgres_only = pytest.mark.skipif(
    connection.vendor != "postgresql", reason="needs PostgreSQL row locking (SKIP LOCKED)"
)


@postgres_only
@pytest.mark.django_db(transaction=True)
class TestConcurrentClaims:
    def test_a_row_locked_elsewhere_is_skipped(self, tmp_path: Path) -> None:
        first = queue(tmp_path, RunKind.BASELINE)
        second = queue(tmp_path, RunKind.BASELINE)
        row, _ = create_runner_key("a")
        locked = threading.Event()
        release = threading.Event()

        def hold_lock() -> None:
            try:
                with transaction.atomic():
                    SandboxRun.objects.select_for_update().get(pk=first.pk)
                    locked.set()
                    release.wait(10)
            finally:
                close_old_connections()
                connection.close()

        holder = threading.Thread(target=hold_lock)
        holder.start()
        try:
            assert locked.wait(10)
            claim = leases.claim_next(row)
            assert claim is not None and claim["run_id"] == second.pk
        finally:
            release.set()
            holder.join(10)

    def test_parallel_claims_never_share_a_run(self, tmp_path: Path) -> None:
        n = 6
        runs = {queue(tmp_path, RunKind.BASELINE).pk for _ in range(n)}
        keys = [create_runner_key(f"k{i}")[0] for i in range(n)]
        start = threading.Barrier(n)
        got: list[int | None] = []
        lock = threading.Lock()

        def claim(k: SandboxRunnerKey) -> None:
            try:
                start.wait(10)
                c = leases.claim_next(k)
                with lock:
                    got.append(None if c is None else c["run_id"])
            finally:
                connection.close()

        threads = [threading.Thread(target=claim, args=(k,)) for k in keys]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        claimed = [g for g in got if g is not None]
        assert len(claimed) == len(set(claimed)) == n
        assert set(claimed) == runs
        assert SandboxRun.objects.filter(status=RunStatus.RUNNING).count() == n

    def test_patched_not_handed_out_while_baseline_is_being_claimed(self, tmp_path: Path) -> None:
        inv = InvestigationFactory()
        baseline = queue(tmp_path, RunKind.BASELINE, inv=inv)
        queue(tmp_path, RunKind.PATCHED, inv=inv)
        row, _ = create_runner_key("a")
        locked = threading.Event()
        release = threading.Event()

        def hold_lock() -> None:
            try:
                with transaction.atomic():
                    SandboxRun.objects.select_for_update().get(pk=baseline.pk)
                    locked.set()
                    release.wait(10)
            finally:
                connection.close()

        holder = threading.Thread(target=hold_lock)
        holder.start()
        try:
            assert locked.wait(10)
            # The baseline is locked (still queued): neither it nor the patched run is handed out.
            assert leases.claim_next(row) is None
        finally:
            release.set()
            holder.join(10)


# --- key management ------------------------------------------------------------------------


class TestRunnerKeyCommand:
    def test_create_list_revoke(self) -> None:
        from io import StringIO

        from django.core.management import call_command
        from django.core.management.base import CommandError

        out = StringIO()
        call_command("runner_key", "create", "sandbox-1", stdout=out)
        token = out.getvalue().strip().splitlines()[-1]
        row = SandboxRunnerKey.objects.get()
        assert token.startswith(f"{row.key_id}.")
        assert runner(token).post(CLAIM).status_code == 204

        out = StringIO()
        call_command("runner_key", "list", stdout=out)
        listing = out.getvalue()
        assert row.key_id in listing and "active" in listing
        assert token.split(".", 1)[1] not in listing

        call_command("runner_key", "revoke", row.key_id, stdout=StringIO())
        assert runner(token).post(CLAIM).status_code == 401
        with pytest.raises(CommandError):
            call_command("runner_key", "revoke", row.key_id, stdout=StringIO())


# -- audit_1 H4: runner keys bound to one organization ----------------------------------------------


class TestOrganizationBoundKeys:
    def test_a_bound_key_claims_only_its_organizations_runs(self, tmp_path: Path) -> None:
        mine = InvestigationFactory()
        theirs = InvestigationFactory()
        assert mine.repository.organization_id != theirs.repository.organization_id
        theirs_run = queue(tmp_path, RunKind.BASELINE, inv=theirs)  # older, first in line
        mine_run = queue(tmp_path, RunKind.BASELINE, inv=mine)
        _, token = create_runner_key("tenant-host", organization=mine.repository.organization)
        body = runner(token).post(CLAIM).json()
        assert body["run_id"] == mine_run.pk
        assert runner(token).post(CLAIM).status_code == 204  # never the other org's run
        theirs_run.refresh_from_db()
        assert theirs_run.status == RunStatus.QUEUED and theirs_run.leased_by is None

    def test_an_unbound_key_is_a_shared_pool(self, tmp_path: Path) -> None:
        first = queue(tmp_path, RunKind.BASELINE)
        _, token = create_runner_key("shared-host")
        assert runner(token).post(CLAIM).json()["run_id"] == first.pk

    def test_runner_key_command_binds_to_an_organization(self) -> None:
        from io import StringIO

        from django.core.management import call_command

        org = InvestigationFactory().repository.organization
        out = StringIO()
        call_command(
            "runner_key", "create", "tenant-host", "--organization", str(org.pk), stdout=out
        )
        key = SandboxRunnerKey.objects.get(name="tenant-host")
        assert key.organization_id == org.pk
        listing = StringIO()
        call_command("runner_key", "list", stdout=listing)
        assert f"org {org.pk}" in listing.getvalue()
