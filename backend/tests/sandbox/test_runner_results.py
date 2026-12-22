"""Phase 6.3 S2: posting sandbox results through the internal job API.

A result is accepted once, only from the key holding the run's lease, only before the lease
runs out, and only if it passes a strict schema (types, sizes, outcomes, test identities).
Text is redacted again on the app side. A valid result is saved exactly as the Celery worker
saves it, the archive is deleted, and the agent is woken once the attempt's runs are done.
"""

import copy
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.sandbox_service import leases
from apps.sandbox_service.executor import SandboxResult
from apps.sandbox_service.models import RunKind, RunStatus, SandboxRun
from apps.sandbox_service.result_schema import MAX_RESULT_BYTES, result_payload
from apps.sandbox_service.runner_auth import create_runner_key
from apps.sandbox_service.services import write_archive
from tests.factories import InvestigationFactory, ProposedFixFactory

pytestmark = pytest.mark.django_db

CLAIM = "/api/internal/sandbox/claim/"
RESULT = "/api/internal/sandbox/result/"
FAKE_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"

GOOD = SandboxResult(
    phase="test",
    install_ok=True,
    exit_code=1,
    output="1 failed, 1 passed",
    junit={"tests": 2, "failures": 1, "errors": 0, "skipped": 0},
    report_status="ok",
    test_results=[
        {
            "node_id": "tests/test_a.py::test_a",
            "outcome": "failed",
            "classname": "tests.test_a",
            "duration": 0.02,
            "failure": {"kind": "call", "exception": "AssertionError"},
        },
        {
            "node_id": "tests/test_b.py::TestB::test_b[x-1]",
            "outcome": "passed",
            "classname": "tests.test_b.TestB",
            "duration": 0.01,
        },
    ],
    rerun=None,
    duration_ms=1234,
)


@pytest.fixture(autouse=True)
def runner_settings(tmp_path: Path) -> Any:
    with override_settings(
        SHARED_WORKSPACE_DIR=str(tmp_path / "shared"),
        SANDBOX_RUNNER_CONCURRENCY=1,
        SANDBOX_LEASE_SECONDS=300,
    ):
        yield


@pytest.fixture
def resumed(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []
    monkeypatch.setattr(leases, "resume_agent", calls.append)
    return calls


def client_for(token: str) -> APIClient:
    client = APIClient(enforce_csrf_checks=True)
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


def queue(tmp_path: Path, kind: RunKind, *, inv: Any = None, attempt: int = 1) -> SandboxRun:
    inv = inv or InvestigationFactory()
    root = tmp_path / f"ws-{inv.pk}-{attempt}-{kind}"
    root.mkdir(parents=True)
    (root / "test_x.py").write_text("def test_x():\n    assert True\n")
    archive = write_archive(
        root, investigation_id=inv.pk, run_number=inv.run_number, label=f"a{attempt}-{kind}"
    )
    return SandboxRun.objects.create(
        investigation=inv,
        proposed_fix=(
            ProposedFixFactory(investigation=inv, attempt_number=attempt)
            if kind == RunKind.PATCHED
            else None
        ),
        run_number=inv.run_number,
        attempt_number=attempt,
        kind=kind,
        archive=archive,
        check_command=["pytest", "-q"],
        install_commands=[],
    )


def claimed(tmp_path: Path, kind: RunKind = RunKind.BASELINE) -> tuple[SandboxRun, APIClient, str]:
    run = queue(tmp_path, kind)
    _, token = create_runner_key(f"k-{run.pk}")
    client = client_for(token)
    body = client.post(CLAIM).json()
    assert body["run_id"] == run.pk
    return run, client, body["lease"]


def post(client: APIClient, run_id: int, lease: str, result: Any) -> Any:
    return client.post(RESULT, {"run_id": run_id, "lease": lease, "result": result}, format="json")


def payload(**changes: Any) -> dict[str, Any]:
    data = copy.deepcopy(result_payload(GOOD))
    data.update(changes)
    return data


# --- a valid result --------------------------------------------------------------------------


class TestAccepted:
    def test_saved_like_the_celery_worker_saves_it(
        self, tmp_path: Path, resumed: list[int], django_capture_on_commit_callbacks: Any
    ) -> None:
        run, client, lease = claimed(tmp_path)
        with django_capture_on_commit_callbacks(execute=True):
            resp = post(client, run.pk, lease, payload())
        assert resp.status_code == 200
        assert resp.json() == {"status": "finished"}
        run.refresh_from_db()
        assert run.status == RunStatus.FINISHED
        assert run.phase == "test" and run.install_ok is True and run.exit_code == 1
        assert run.output_tail == "1 failed, 1 passed"
        assert run.junit == GOOD.junit
        assert run.report_status == "ok"
        assert run.test_results == GOOD.test_results
        assert run.failing_node_ids() == ["tests/test_a.py::test_a"]
        assert run.duration_ms == 1234
        assert run.finished_at is not None
        assert run.lease_hash == "" and run.lease_expires_at is None
        assert run.leased_by is not None  # kept: who ran it
        assert not (tmp_path / "shared" / run.archive).exists()
        assert resumed == [run.investigation_id]

    def test_text_is_redacted_again(self, tmp_path: Path, resumed: list[int]) -> None:
        run, client, lease = claimed(tmp_path)
        data = payload(output=f"token {FAKE_TOKEN} leaked", error="")
        data["test_results"][0]["classname"] = f"tests.{FAKE_TOKEN}"
        assert post(client, run.pk, lease, data).status_code == 200
        run.refresh_from_db()
        assert FAKE_TOKEN not in run.output_tail and "[REDACTED]" in run.output_tail
        assert FAKE_TOKEN not in json.dumps(run.test_results)

    def test_setup_error_is_stored_as_sandbox_error(
        self, tmp_path: Path, resumed: list[int]
    ) -> None:
        run, client, lease = claimed(tmp_path)
        data = result_payload(SandboxResult(phase="setup", error=f"boom {FAKE_TOKEN}"))
        assert post(client, run.pk, lease, data).status_code == 200
        run.refresh_from_db()
        assert run.status == RunStatus.ERROR
        assert run.error.startswith("boom") and FAKE_TOKEN not in run.error

    def test_rerun_results_are_kept(self, tmp_path: Path, resumed: list[int]) -> None:
        run, client, lease = claimed(tmp_path)
        rerun = {
            "tests": ["tests/test_a.py::test_a"],
            "status": "ok",
            "exit_code": 0,
            "timed_out": False,
            "results": [
                {"node_id": "tests/test_a.py::test_a", "outcome": "passed", "classname": "t"}
            ],
        }
        assert post(client, run.pk, lease, payload(rerun=rerun)).status_code == 200
        run.refresh_from_db()
        assert run.rerun_results == rerun

    def test_no_report_is_kept_as_no_report(self, tmp_path: Path, resumed: list[int]) -> None:
        run, client, lease = claimed(tmp_path)
        data = payload(report_status="missing", test_results=None, junit=None)
        assert post(client, run.pk, lease, data).status_code == 200
        run.refresh_from_db()
        assert run.test_results is None and run.failing_node_ids() is None


# --- the lease ------------------------------------------------------------------------------


class TestLease:
    def test_replayed_result_is_409(self, tmp_path: Path, resumed: list[int]) -> None:
        run, client, lease = claimed(tmp_path)
        assert post(client, run.pk, lease, payload()).status_code == 200
        before = SandboxRun.objects.get(pk=run.pk).finished_at
        assert post(client, run.pk, lease, payload(exit_code=0)).status_code == 409
        run.refresh_from_db()
        assert run.exit_code == 1 and run.finished_at == before

    def test_wrong_lease_is_409(self, tmp_path: Path) -> None:
        run, client, _ = claimed(tmp_path)
        assert post(client, run.pk, "x" * 43, payload()).status_code == 409
        assert SandboxRun.objects.get(pk=run.pk).status == RunStatus.RUNNING

    def test_another_keys_run_is_409(self, tmp_path: Path) -> None:
        run, _, lease = claimed(tmp_path)
        _, other = create_runner_key("other")
        assert post(client_for(other), run.pk, lease, payload()).status_code == 409

    def test_unknown_run_is_409(self, tmp_path: Path) -> None:
        _, client, lease = claimed(tmp_path)
        assert post(client, 999999, lease, payload()).status_code == 409

    def test_run_taken_by_the_celery_worker_is_409(self, tmp_path: Path) -> None:
        run = queue(tmp_path, RunKind.BASELINE)
        row, token = create_runner_key("a")
        SandboxRun.objects.filter(pk=run.pk).update(status=RunStatus.RUNNING, leased_by=row)
        assert post(client_for(token), run.pk, "x" * 43, payload()).status_code == 409

    def test_late_result_is_410_and_changes_nothing(self, tmp_path: Path) -> None:
        run, client, lease = claimed(tmp_path)
        SandboxRun.objects.filter(pk=run.pk).update(
            lease_expires_at=timezone.now() - timedelta(seconds=1)
        )
        assert post(client, run.pk, lease, payload()).status_code == 410
        run.refresh_from_db()
        assert run.status == RunStatus.RUNNING and run.exit_code is None

    def test_result_after_requeue_is_409(self, tmp_path: Path) -> None:
        run, client, lease = claimed(tmp_path)
        SandboxRun.objects.filter(pk=run.pk).update(
            lease_expires_at=timezone.now() - timedelta(seconds=1)
        )
        leases.release_expired_leases()
        assert post(client, run.pk, lease, payload()).status_code == 409
        assert SandboxRun.objects.get(pk=run.pk).status == RunStatus.QUEUED

    def test_needs_the_runner_credential(self, tmp_path: Path) -> None:
        run, _, lease = claimed(tmp_path)
        resp = APIClient().post(
            RESULT, {"run_id": run.pk, "lease": lease, "result": payload()}, format="json"
        )
        assert resp.status_code == 401


# --- size and schema -------------------------------------------------------------------------


def _unsafe(**changes: Any) -> dict[str, Any]:
    return payload(**changes)


def _with_test(**entry: Any) -> dict[str, Any]:
    data = payload()
    data["test_results"][0].update(entry)
    return data


def _without(key: str) -> dict[str, Any]:
    data = payload()
    del data[key]
    return data


MALFORMED: dict[str, Any] = {
    "not an object": "nope",
    "missing field": _without("phase"),
    "unknown field": payload(sneaky=True),
    "bad phase": payload(phase="deploy"),
    "string exit code": payload(exit_code="0"),
    "bool as int": payload(exit_code=True),
    "huge exit code": payload(exit_code=2**40),
    "string install_ok": payload(install_ok="yes"),
    "negative duration": payload(duration_ms=-1),
    "output too long": payload(output="x" * 30_000),
    "error too long": payload(error="x" * 2_000),
    "bad report status": payload(report_status="great"),
    "ok report without tests": payload(report_status="ok", test_results=None),
    "tests without ok report": payload(report_status="missing"),
    "junit extra key": payload(
        junit={"tests": 1, "failures": 0, "errors": 0, "skipped": 0, "x": 1}
    ),
    "junit negative": payload(junit={"tests": -1, "failures": 0, "errors": 0, "skipped": 0}),
    "junit missing key": payload(junit={"tests": 1}),
    "too many tests": payload(
        test_results=[
            {"node_id": f"t.py::test_{i}", "outcome": "passed", "classname": "t"}
            for i in range(20_001)
        ]
    ),
    "test not an object": payload(test_results=["t.py::test_a"]),
    "bad outcome": _with_test(outcome="xpassed-ish"),
    "unknown test key": _with_test(stdout="captured"),
    "duplicate node id": payload(
        test_results=[
            {"node_id": "t.py::test_a", "outcome": "passed", "classname": "t"},
            {"node_id": "t.py::test_a", "outcome": "failed", "classname": "t"},
        ]
    ),
    "node id with ..": _with_test(node_id="../evil.py::test_x"),
    "absolute node id": _with_test(node_id="/etc/evil.py::test_x"),
    "node id not .py": _with_test(node_id="tests/test_a.txt::test_a"),
    "node id control char": _with_test(node_id="t.py::test_\x07"),
    "node id with a secret": _with_test(node_id=f"t.py::test_x[{FAKE_TOKEN}]"),
    "node id too long": _with_test(node_id="t.py::" + "a" * 600),
    "bad failure kind": _with_test(failure={"kind": "boom", "exception": "X"}),
    "bad exception name": _with_test(failure={"kind": "call", "exception": "rm -rf /"}),
    "failure extra key": _with_test(failure={"kind": "call", "exception": "X", "message": "m"}),
    "string duration": _with_test(duration="fast"),
    "rerun unsafe id": payload(
        rerun={"tests": ["--pdb"], "status": "ok", "exit_code": 0, "timed_out": False}
    ),
    "rerun too many": payload(
        rerun={
            "tests": [f"t.py::test_{i}" for i in range(11)],
            "status": "skipped",
            "detail": "x",
            "results": None,
        }
    ),
    "rerun bad status": payload(rerun={"tests": [], "status": "great", "results": None}),
    "rerun unknown key": payload(rerun={"tests": [], "status": "skipped", "cmd": "sh"}),
    "install_commands not accepted": payload(install_commands=[["sh", "-c", "x"]]),
}


class TestRejected:
    @pytest.mark.parametrize("case", sorted(MALFORMED))
    def test_malformed_result_is_400_and_changes_nothing(
        self, tmp_path: Path, resumed: list[int], case: str
    ) -> None:
        run, client, lease = claimed(tmp_path)
        resp = client.post(
            RESULT,
            {"run_id": run.pk, "lease": lease, "result": MALFORMED[case]},
            format="json",
        )
        assert resp.status_code in (400, 413), case
        run.refresh_from_db()
        assert run.status == RunStatus.RUNNING and run.exit_code is None
        assert run.lease_hash != ""  # the runner may still post a correct result
        assert resumed == []

    @pytest.mark.parametrize(
        "body",
        [{}, {"run_id": 1, "lease": "x"}, {"run_id": "1", "lease": "x", "result": {}}],
    )
    def test_malformed_envelope_is_400(self, tmp_path: Path, body: dict[str, Any]) -> None:
        _, client, _ = claimed(tmp_path)
        assert client.post(RESULT, body, format="json").status_code == 400

    def test_oversized_body_is_413(self, tmp_path: Path) -> None:
        run, client, lease = claimed(tmp_path)
        big = json.dumps({"run_id": run.pk, "lease": lease, "result": payload()})
        big += " " * (MAX_RESULT_BYTES + 1 - len(big))
        resp = client.post(RESULT, data=big, content_type="application/json")
        assert resp.status_code == 413
        assert SandboxRun.objects.get(pk=run.pk).status == RunStatus.RUNNING

    def test_a_large_valid_report_fits(self, tmp_path: Path, resumed: list[int]) -> None:
        run, client, lease = claimed(tmp_path)
        tests = [
            {
                "node_id": f"tests/test_module_{i // 100}.py::TestSomething::test_case_{i}[p]",
                "outcome": "passed",
                "classname": f"tests.test_module_{i // 100}.TestSomething",
                "duration": 0.001,
            }
            for i in range(20_000)
        ]
        data = payload(
            test_results=tests,
            exit_code=0,
            junit={"tests": 20_000, "failures": 0, "errors": 0, "skipped": 0},
            output="x" * 20_000,
        )
        assert post(client, run.pk, lease, data).status_code == 200


# --- waking the agent --------------------------------------------------------------------------


class TestResume:
    def test_agent_woken_once_when_the_attempt_is_done(
        self, tmp_path: Path, resumed: list[int], django_capture_on_commit_callbacks: Any
    ) -> None:
        inv = InvestigationFactory()
        baseline = queue(tmp_path, RunKind.BASELINE, inv=inv)
        patched = queue(tmp_path, RunKind.PATCHED, inv=inv)
        _, token = create_runner_key("a")
        client = client_for(token)

        first = client.post(CLAIM).json()
        assert first["run_id"] == baseline.pk
        with django_capture_on_commit_callbacks(execute=True):
            assert post(client, baseline.pk, first["lease"], payload()).status_code == 200
        assert resumed == []  # the patched run is still to come

        second = client.post(CLAIM).json()
        assert second["run_id"] == patched.pk
        assert second["known_failures"] == ["tests/test_a.py::test_a"]
        with django_capture_on_commit_callbacks(execute=True):
            assert (
                post(client, patched.pk, second["lease"], payload(exit_code=0)).status_code == 200
            )
            assert post(client, patched.pk, second["lease"], payload()).status_code == 409
        assert resumed == [inv.pk]

    def test_single_run_attempt_wakes_the_agent(
        self, tmp_path: Path, resumed: list[int], django_capture_on_commit_callbacks: Any
    ) -> None:
        run, client, lease = claimed(tmp_path, RunKind.PATCHED)
        with django_capture_on_commit_callbacks(execute=True):
            assert post(client, run.pk, lease, payload()).status_code == 200
        assert resumed == [run.investigation_id]

    def test_lost_host_waits_for_the_rest_of_the_attempt(
        self, tmp_path: Path, resumed: list[int], django_capture_on_commit_callbacks: Any
    ) -> None:
        inv = InvestigationFactory()
        baseline = queue(tmp_path, RunKind.BASELINE, inv=inv)
        queue(tmp_path, RunKind.PATCHED, inv=inv)
        SandboxRun.objects.filter(pk=baseline.pk).update(claim_count=leases.MAX_CLAIMS)
        _, token = create_runner_key("a")
        client = client_for(token)
        client.post(CLAIM)
        SandboxRun.objects.filter(pk=baseline.pk).update(
            lease_expires_at=timezone.now() - timedelta(seconds=1)
        )
        with django_capture_on_commit_callbacks(execute=True):
            leases.release_expired_leases()
        assert SandboxRun.objects.get(pk=baseline.pk).status == RunStatus.ERROR
        assert resumed == []  # patched still queued: the agent would only wait again


def test_malformed_json_is_400(tmp_path: Path) -> None:
    run, client, _ = claimed(tmp_path)
    resp = client.post(RESULT, data='{"run_id": 1, "lease": ', content_type="application/json")
    assert resp.status_code == 400
    assert SandboxRun.objects.get(pk=run.pk).status == RunStatus.RUNNING


class TestCanary:
    """audit_2 H1: the canary outcome is stored on its own field, strictly checked."""

    def test_canary_outcome_is_saved(self, tmp_path: Path, resumed: list[int]) -> None:
        run, client, lease = claimed(tmp_path)
        assert post(client, run.pk, lease, payload(canary="skipped")).status_code == 200
        run.refresh_from_db()
        assert run.canary == "skipped"

    def test_missing_canary_is_saved_as_unknown(self, tmp_path: Path, resumed: list[int]) -> None:
        run, client, lease = claimed(tmp_path)
        data = payload()
        data.pop("canary", None)
        assert post(client, run.pk, lease, data).status_code == 200
        run.refresh_from_db()
        assert run.canary == ""

    @pytest.mark.parametrize("bad", ["passed!", 3, None, "x" * 50])
    def test_odd_canary_values_are_refused(self, tmp_path: Path, bad: Any) -> None:
        run, client, lease = claimed(tmp_path)
        assert post(client, run.pk, lease, payload(canary=bad)).status_code == 400
