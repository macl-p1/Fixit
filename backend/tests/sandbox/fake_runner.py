"""A stand-in for sandbox-runner (Phase 6.3) that drives the real internal job API.

It claims runs over HTTP (Django's test client), checks the archive's SHA-256 against the
claim, runs the job with a given executor (fake or scripted), and posts the result with its
lease, exactly as the real runner will. The archive is read from the shared folder by the
run's name because the download URL arrives with the storage step (S3).
"""

import hashlib
from typing import Any

from django.test import override_settings
from rest_framework.test import APIClient

from apps.sandbox_service.executor import SandboxJob
from apps.sandbox_service.models import SandboxRun
from apps.sandbox_service.result_schema import result_payload
from apps.sandbox_service.runner_auth import create_runner_key
from apps.sandbox_service.services import archive_path

CLAIM = "/api/internal/sandbox/claim/"
HEARTBEAT = "/api/internal/sandbox/heartbeat/"
RESULT = "/api/internal/sandbox/result/"


class FakeRunner:
    def __init__(self, executor: Any, name: str = "fake-runner") -> None:
        self.executor = executor
        _, token = create_runner_key(name)
        self.client = APIClient(enforce_csrf_checks=True)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        self.claims: list[dict[str, Any]] = []

    def run_once(self) -> bool:
        """Claim, run and report one job. False when there was nothing to claim."""
        resp = self.client.post(CLAIM)
        if resp.status_code == 204:
            return False
        assert resp.status_code == 200, resp.content
        claim = resp.json()
        self.claims.append(claim)
        data = archive_path(SandboxRun.objects.get(pk=claim["run_id"]).archive).read_bytes()
        assert hashlib.sha256(data).hexdigest() == claim["archive_sha256"]
        assert len(data) == claim["archive_size"]
        beat = self.client.post(
            HEARTBEAT, {"run_id": claim["run_id"], "lease": claim["lease"]}, format="json"
        )
        assert beat.status_code == 200, beat.content
        job = SandboxJob(
            archive=data,
            check=claim["check"],
            install=claim["install"],
            label=claim["label"],
            known_failures=claim["known_failures"],
        )
        result = self.executor.run(job)
        posted = self.client.post(
            RESULT,
            {"run_id": claim["run_id"], "lease": claim["lease"], "result": result_payload(result)},
            format="json",
        )
        assert posted.status_code == 200, posted.content
        return True

    def drain(self) -> int:
        done = 0
        while self.run_once():
            done += 1
        return done


class ApiRunnerSandbox:
    """A SandboxDispatcher for agent tests: on submit, a FakeRunner works through the queue
    via the job API (in place of InlineSandbox, which calls the services directly)."""

    def __init__(self, executor: Any) -> None:
        self.executor = executor
        self.runner: FakeRunner | None = None

    def submit(self, investigation_id: int, run_number: int, attempt: int) -> None:
        with override_settings(SANDBOX_DISPATCH="runner"):
            if self.runner is None:
                self.runner = FakeRunner(self.executor)
            self.runner.drain()
