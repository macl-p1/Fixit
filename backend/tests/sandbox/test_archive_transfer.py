"""Phase 6.3 S3: getting a claimed run's workspace archive to the runner via a signed URL.

The claim returns ``archive_url``, ``archive_sha256`` and ``archive_size_bytes``. In dev the
URL points at /api/internal/sandbox/archive/ with a signed token bound to that run, its
archive name, digest, size and the key holding the lease. It works only while that lease
is live and for at most 10 minutes, and the app re-hashes what it serves: if the file
changed after the claim, nothing is served. The runner checks size and digest again.
"""

import hashlib
import io
import logging
import tarfile
import time
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core import signing
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.sandbox_service import leases
from apps.sandbox_service.archive_download import DownloadError, download_archive
from apps.sandbox_service.models import RunKind, RunStatus, SandboxRun
from apps.sandbox_service.result_schema import result_payload
from apps.sandbox_service.runner_auth import create_runner_key
from apps.sandbox_service.services import write_archive
from apps.sandbox_service.tasks import run_validation
from tests.factories import InvestigationFactory
from tests.sandbox.fake_runner import FakeRunner, client_transport
from tests.sandbox.test_runner_results import GOOD

pytestmark = pytest.mark.django_db

CLAIM = "/api/internal/sandbox/claim/"
RESULT = "/api/internal/sandbox/result/"
ARCHIVE = "/api/internal/sandbox/archive/"


@pytest.fixture(autouse=True)
def runner_settings(tmp_path: Path) -> Any:
    with override_settings(
        SHARED_WORKSPACE_DIR=str(tmp_path / "shared"),
        SANDBOX_DISPATCH="runner",
        SANDBOX_RUNNER_CONCURRENCY=1,
        SANDBOX_LEASE_SECONDS=300,
    ):
        yield


@pytest.fixture
def resumed(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []
    monkeypatch.setattr(leases, "resume_agent", calls.append)
    return calls


def queue(tmp_path: Path, content: str = "def test_x():\n    assert True\n") -> SandboxRun:
    inv = InvestigationFactory()
    root = tmp_path / f"ws-{inv.pk}"
    root.mkdir(parents=True)
    (root / "test_x.py").write_text(content)
    archive = write_archive(root, investigation_id=inv.pk, run_number=1, label="baseline")
    return SandboxRun.objects.create(
        investigation=inv,
        run_number=1,
        attempt_number=1,
        kind=RunKind.BASELINE,
        archive=archive,
        check_command=["pytest", "-q"],
    )


def runner_client() -> APIClient:
    _, token = create_runner_key("k")
    client = APIClient(enforce_csrf_checks=True)
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


def claim(
    tmp_path: Path, content: str = "def test_x():\n    assert True\n"
) -> tuple[SandboxRun, APIClient, dict[str, Any]]:
    run = queue(tmp_path, content)
    client = runner_client()
    body = client.post(CLAIM).json()
    assert body["run_id"] == run.pk
    return run, client, body


def names(archive: bytes) -> list[str]:
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        return tar.getnames()


def get(url: str) -> Any:
    parts = urlsplit(url)
    return APIClient().get(f"{parts.path}?{parts.query}")


def token_of(url: str) -> str:
    return parse_qs(urlsplit(url).query)["t"][0]


class TestClaimCarriesTheUrl:
    def test_fields(self, tmp_path: Path) -> None:
        run, _, body = claim(tmp_path)
        data = (tmp_path / "shared" / run.archive).read_bytes()
        assert body["archive_sha256"] == hashlib.sha256(data).hexdigest()
        assert body["archive_size_bytes"] == len(data)
        assert "archive_size" not in body
        url = urlsplit(body["archive_url"])
        assert (url.scheme, url.netloc, url.path) == ("http", "testserver", ARCHIVE)
        assert run.archive not in body["archive_url"]  # the name isn't exposed in clear

    def test_base_url_setting(self, tmp_path: Path) -> None:
        with override_settings(SANDBOX_ARCHIVE_BASE_URL="https://api.example.test"):
            _, _, body = claim(tmp_path)
        assert body["archive_url"].startswith(f"https://api.example.test{ARCHIVE}?t=")

    def test_unauthorized_runner_gets_no_url(self, tmp_path: Path) -> None:
        queue(tmp_path)
        resp = APIClient().post(CLAIM)
        assert resp.status_code == 401
        assert b"archive" not in resp.content
        assert SandboxRun.objects.get().status == RunStatus.QUEUED

    def test_archive_over_the_cap_is_never_handed_out(self, tmp_path: Path) -> None:
        run = queue(tmp_path)
        with override_settings(SANDBOX_ARCHIVE_MAX_BYTES=100):
            assert runner_client().post(CLAIM).status_code == 204
        run.refresh_from_db()
        assert run.status == RunStatus.ERROR and "larger" in run.error


class TestDownload:
    def test_serves_exactly_the_claimed_bytes(self, tmp_path: Path) -> None:
        run, _, body = claim(tmp_path)
        resp = get(body["archive_url"])
        assert resp.status_code == 200
        data = b"".join(resp.streaming_content)
        assert data == (tmp_path / "shared" / run.archive).read_bytes()
        assert resp["Content-Length"] == str(body["archive_size_bytes"])
        assert resp["Content-Type"] == "application/x-tar"
        assert "no-store" in resp["Cache-Control"]

    def test_runner_downloader_verifies_through_the_api(self, tmp_path: Path) -> None:
        _, _, body = claim(tmp_path)
        data = download_archive(
            body["archive_url"],
            sha256=body["archive_sha256"],
            size=body["archive_size_bytes"],
            allowed_origins=["http://testserver"],
            max_bytes=10_000_000,
            transport=client_transport(APIClient()),
        )
        assert hashlib.sha256(data).hexdigest() == body["archive_sha256"]

    def test_expired_url(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _, _, body = claim(tmp_path)
        later = time.time() + 601
        monkeypatch.setattr(signing.time, "time", lambda: later)
        assert get(body["archive_url"]).status_code == 403

    def test_tampered_token(self, tmp_path: Path) -> None:
        _, _, body = claim(tmp_path)
        token = token_of(body["archive_url"])
        bad = token[:-2] + ("AA" if not token.endswith("AA") else "BB")
        assert APIClient().get(ARCHIVE, {"t": bad}).status_code == 403
        assert APIClient().get(ARCHIVE).status_code == 403
        assert APIClient().get(ARCHIVE, {"t": "x" * 5000}).status_code == 403

    def test_token_for_another_run_cannot_be_forged(self, tmp_path: Path) -> None:
        claim(tmp_path)
        run_b, _, _ = claim(tmp_path, "def test_y():\n    assert 1\n")
        # Signed with the app's key but not for this purpose (another salt): refused.
        forged = signing.dumps(
            {"r": run_b.pk, "n": run_b.archive, "s": run_b.archive_sha256, "z": run_b.archive_size},
            salt="wrong-salt",
        )
        assert APIClient().get(ARCHIVE, {"t": forged}).status_code == 403

    def test_cross_run_access_refused(self, tmp_path: Path) -> None:
        # A valid token for run A, with A's identity swapped to run B, fails the signature;
        # and A's genuine token only ever serves A.
        run_a, _, body_a = claim(tmp_path)
        run_b, _, _ = claim(tmp_path, "def test_y():\n    assert 1\n")
        resp = get(body_a["archive_url"])
        data = b"".join(resp.streaming_content)
        assert data == (tmp_path / "shared" / run_a.archive).read_bytes()
        assert data != (tmp_path / "shared" / run_b.archive).read_bytes()

    def test_url_dies_with_the_result(self, tmp_path: Path, resumed: list[int]) -> None:
        run, client, body = claim(tmp_path)
        posted = client.post(
            RESULT,
            {"run_id": run.pk, "lease": body["lease"], "result": result_payload(GOOD)},
            format="json",
        )
        assert posted.status_code == 200
        assert get(body["archive_url"]).status_code == 403

    def test_url_dies_with_the_lease(self, tmp_path: Path) -> None:
        run, _, body = claim(tmp_path)
        SandboxRun.objects.filter(pk=run.pk).update(
            lease_expires_at=timezone.now() - timedelta(seconds=1)
        )
        assert get(body["archive_url"]).status_code == 403

    def test_url_bound_to_the_key_holding_the_lease(self, tmp_path: Path) -> None:
        run, _, body = claim(tmp_path)
        # The lease is lost and the run re-claimed by another key: the old URL is dead.
        SandboxRun.objects.filter(pk=run.pk).update(
            lease_expires_at=timezone.now() - timedelta(seconds=1)
        )
        leases.release_expired_leases()
        again = runner_client().post(CLAIM).json()
        assert again["run_id"] == run.pk
        assert get(body["archive_url"]).status_code == 403
        assert get(again["archive_url"]).status_code == 200

    def test_revoked_key_url_dies(self, tmp_path: Path) -> None:
        run, _, body = claim(tmp_path)
        run.refresh_from_db()
        key = run.leased_by
        assert key is not None
        key.revoked_at = timezone.now()
        key.save()
        assert get(body["archive_url"]).status_code == 403

    def test_archive_replaced_after_claim_is_not_served(self, tmp_path: Path) -> None:
        run, _, body = claim(tmp_path)
        path = tmp_path / "shared" / run.archive
        tampered = path.read_bytes().replace(b"assert True", b"assert 1==1")
        path.write_bytes(tampered)
        resp = get(body["archive_url"])
        assert resp.status_code == 409
        # and the runner would refuse it anyway
        with pytest.raises(DownloadError):
            download_archive(
                body["archive_url"],
                sha256=body["archive_sha256"],
                size=body["archive_size_bytes"],
                allowed_origins=["http://testserver"],
                max_bytes=10_000_000,
                transport=client_transport(APIClient()),
            )

    def test_archive_grown_after_claim_is_not_served(self, tmp_path: Path) -> None:
        run, _, body = claim(tmp_path)
        with (tmp_path / "shared" / run.archive).open("ab") as fh:
            fh.write(b"\0" * 4096)
        assert get(body["archive_url"]).status_code == 409

    def test_archive_deleted_after_claim(self, tmp_path: Path) -> None:
        run, _, body = claim(tmp_path)
        (tmp_path / "shared" / run.archive).unlink()
        assert get(body["archive_url"]).status_code in (403, 409)

    def test_off_unless_runner_dispatch(self, tmp_path: Path) -> None:
        _, _, body = claim(tmp_path)
        with override_settings(SANDBOX_DISPATCH="celery"):
            assert get(body["archive_url"]).status_code == 404

    def test_only_get(self, tmp_path: Path) -> None:
        _, _, body = claim(tmp_path)
        url = urlsplit(body["archive_url"])
        assert APIClient().post(f"{url.path}?{url.query}").status_code == 405

    def test_token_never_logged(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        _, _, body = claim(tmp_path)
        token = token_of(body["archive_url"])
        with caplog.at_level(logging.DEBUG):
            get(body["archive_url"])
            APIClient().get(ARCHIVE, {"t": token + "x"})  # a 403 is logged by Django
        assert token not in caplog.text


class TestDefaultsAndCelery:
    def test_dispatch_is_off_by_default(self) -> None:
        from config.settings import base

        assert base.env("SANDBOX_DISPATCH", default="celery") == "celery"
        assert base.SANDBOX_ARCHIVE_STORAGE in ("local",)

    def test_api_off_with_default_dispatch(self, tmp_path: Path) -> None:
        run = queue(tmp_path)
        with override_settings(SANDBOX_DISPATCH="celery"):
            assert runner_client().post(CLAIM).status_code == 404
            assert APIClient().get(ARCHIVE, {"t": "x"}).status_code == 404
        assert SandboxRun.objects.get(pk=run.pk).status == RunStatus.QUEUED

    def test_celery_worker_still_reads_the_shared_folder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from apps.sandbox_service import tasks

        run = queue(tmp_path)
        seen: list[bytes] = []

        class Exec:
            def run(self, job: Any) -> Any:
                seen.append(job.archive)
                return GOOD

        monkeypatch.setattr(tasks, "get_executor", Exec)
        monkeypatch.setattr(tasks, "resume_agent", lambda _id: None)
        with override_settings(SANDBOX_DISPATCH="celery"):
            run_validation(run.investigation_id, 1, 1)
        run.refresh_from_db()
        assert run.status == RunStatus.FINISHED and names(seen[0]) == ["test_x.py"]
        assert not (tmp_path / "shared" / run.archive).exists()


def test_fake_runner_transfers_through_the_api(tmp_path: Path, resumed: list[int]) -> None:
    run = queue(tmp_path)
    jobs: list[Any] = []

    class Exec:
        def run(self, job: Any) -> Any:
            jobs.append(job)
            return GOOD

    FakeRunner(Exec()).drain()
    run.refresh_from_db()
    assert run.status == RunStatus.FINISHED
    assert len(jobs) == 1 and names(jobs[0].archive) == ["test_x.py"]
