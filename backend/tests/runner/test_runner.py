"""Phase 6.3 S4: the sandbox-runner loop, with a fake API, executor and Docker client.

Per job: download and verify the archive (nothing runs on a bad one), run the unchanged
executor while a heartbeat thread keeps the lease, then post the result, retrying while it
makes sense. A lost lease stops the job's containers and posts nothing. Between jobs: back
off on errors, never hold more than ``concurrency`` jobs, and sweep leftover sandbox
containers at startup. The key, leases and archive URLs never reach the logs.
"""

import logging
import threading
import time
from dataclasses import replace
from typing import Any

import pytest

from apps.sandbox_service.archive_download import DownloadError
from apps.sandbox_service.executor import SandboxJob, SandboxResult
from apps.sandbox_service.result_schema import result_payload
from sandbox_runner.api import ApiError, Claim, KeyRejected, LeaseLost
from sandbox_runner.config import RunnerConfig
from sandbox_runner.runner import Runner

KEY = "0123456789abcdef." + "k" * 43
LEASE = "LEASE" + "x" * 38
URL = "https://api.example.test/api/internal/sandbox/archive/?t=SECRETTOKEN"
ARCHIVE = b"tar-bytes"
RESULT = SandboxResult(
    phase="test",
    install_ok=True,
    exit_code=0,
    output="1 passed",
    junit={"tests": 1, "failures": 0, "errors": 0, "skipped": 0},
    duration_ms=5,
)


def cfg(**changes: Any) -> RunnerConfig:
    base = RunnerConfig(
        api_url="https://api.example.test",
        key=KEY,
        archive_origins=("https://api.example.test",),
        concurrency=1,
        poll_seconds=0.01,
        max_backoff_seconds=0.08,
        heartbeat_seconds=0.02,
        max_archive_bytes=1_000_000,
        post_retry_seconds=0.2,
        sweep=True,
    )
    return replace(base, **changes)


def claim(run_id: int = 1, kind: str = "baseline") -> Claim:
    return Claim(
        run_id=run_id,
        lease=LEASE,
        label=f"inv-1-run-1-attempt-1-{kind}",
        check=["pytest", "-q"],
        install=[],
        known_failures=["t.py::a"] if kind == "patched" else None,
        archive_url=URL,
        archive_sha256="a" * 64,
        archive_size_bytes=len(ARCHIVE),
    )


class FakeApi:
    def __init__(self, claims: list[Any] | None = None) -> None:
        self.claims = list(claims or [])
        self.claim_calls = 0
        self.beats: list[int] = []
        self.posted: list[tuple[int, dict[str, Any]]] = []
        self.heartbeat_error: Exception | None = None
        self.post_errors: list[Exception] = []
        self.released: list[int] = []
        self.release_error: Exception | None = None
        self.lock = threading.Lock()

    def claim(self) -> Claim | None:
        with self.lock:
            self.claim_calls += 1
            if not self.claims:
                return None
            item = self.claims.pop(0)
        if isinstance(item, Exception):
            raise item
        return item  # type: ignore[no-any-return]

    def heartbeat(self, c: Claim) -> None:
        self.beats.append(c.run_id)
        if self.heartbeat_error:
            raise self.heartbeat_error

    def release(self, c: Claim) -> None:
        self.released.append(c.run_id)
        if self.release_error:
            raise self.release_error

    def post_result(self, c: Claim, payload: dict[str, Any]) -> str:
        if self.post_errors:
            raise self.post_errors.pop(0)
        self.posted.append((c.run_id, payload))
        return "finished"


class FakeExecutor:
    def __init__(self, delay: float = 0.0, result: SandboxResult = RESULT) -> None:
        self.delay = delay
        self.result = result
        self.jobs: list[SandboxJob] = []
        self.release: threading.Event | None = None
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()

    def run(self, job: SandboxJob) -> SandboxResult:
        with self.lock:
            self.jobs.append(job)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if self.release is not None:
                self.release.wait(5)
            time.sleep(self.delay)
            return self.result
        finally:
            with self.lock:
                self.active -= 1


class FakeContainer:
    def __init__(self, log: list[str], name: str) -> None:
        self.log, self.name = log, name

    def kill(self) -> None:
        self.log.append(f"kill {self.name}")

    def remove(self, force: bool = False) -> None:
        self.log.append(f"remove {self.name}")


class FakeDocker:
    def __init__(self) -> None:
        self.log: list[str] = []
        self.filters: list[dict[str, str]] = []
        outer = self

        class Containers:
            def list(self, all: bool = False, filters: dict[str, str] | None = None) -> list[Any]:
                outer.filters.append(filters or {})
                return [FakeContainer(outer.log, "c1"), FakeContainer(outer.log, "c2")]

        self.containers = Containers()


def downloader(data: bytes = ARCHIVE, error: Exception | None = None) -> Any:
    calls: list[dict[str, Any]] = []

    def download(url: str, **kw: Any) -> bytes:
        calls.append({"url": url, **kw})
        if error:
            raise error
        return data

    download.calls = calls  # type: ignore[attr-defined]
    return download


def make(
    api: FakeApi, executor: FakeExecutor | None = None, **kw: Any
) -> tuple[Runner, FakeDocker]:
    docker = FakeDocker()
    runner = Runner(
        kw.pop("config", cfg()),
        api,
        executor or FakeExecutor(),
        docker=docker,
        download=kw.pop("download", downloader()),
    )
    return runner, docker


# --- one job ---------------------------------------------------------------------------------


def test_happy_path() -> None:
    api, ex = FakeApi(), FakeExecutor()
    download = downloader()
    runner, _ = make(api, ex, download=download)
    assert runner.process(claim(1, "patched")) == "posted"
    call = download.calls[0]
    assert call["url"] == URL
    assert call["sha256"] == "a" * 64 and call["size"] == len(ARCHIVE)
    assert call["allowed_origins"] == ("https://api.example.test",)
    assert call["max_bytes"] == 1_000_000
    job = ex.jobs[0]
    assert job == SandboxJob(
        archive=ARCHIVE,
        check=["pytest", "-q"],
        install=[],
        label="inv-1-run-1-attempt-1-patched",
        known_failures=["t.py::a"],
    )
    assert api.posted == [(1, result_payload(RESULT))]


def test_claim_env_is_forwarded_to_the_executor() -> None:
    api, ex = FakeApi(), FakeExecutor()
    runner, _ = make(api, ex)
    job_claim = replace(claim(1, "patched"), env={"INVOICE_CURRENCY": "EUR"})
    assert runner.process(job_claim) == "posted"
    assert ex.jobs[0].env == {"INVOICE_CURRENCY": "EUR"}


def test_bad_archive_never_runs_and_reports_a_setup_error() -> None:
    api, ex = FakeApi(), FakeExecutor()
    runner, _ = make(
        api, ex, download=downloader(error=DownloadError("archive SHA-256 doesn't match the claim"))
    )
    assert runner.process(claim()) == "posted"
    assert ex.jobs == []
    payload = api.posted[0][1]
    assert payload["phase"] == "setup"
    assert payload["error"].startswith("archive download failed: archive SHA-256")
    assert "SECRETTOKEN" not in payload["error"]


def test_executor_crash_is_reported() -> None:
    class Boom(FakeExecutor):
        def run(self, job: SandboxJob) -> SandboxResult:
            raise RuntimeError("docker went away")

    api = FakeApi()
    runner, _ = make(api, Boom())
    assert runner.process(claim()) == "posted"
    assert api.posted[0][1]["phase"] == "setup"
    assert api.posted[0][1]["error"] == "runner error: RuntimeError"


def test_heartbeats_while_running() -> None:
    api = FakeApi()
    runner, _ = make(api, FakeExecutor(delay=0.15))
    runner.process(claim(5))
    assert len(api.beats) >= 3 and set(api.beats) == {5}


def test_lost_lease_stops_the_containers_and_posts_nothing() -> None:
    api = FakeApi()
    api.heartbeat_error = LeaseLost("lease gone")
    runner, docker = make(api, FakeExecutor(delay=0.15))
    assert runner.process(claim(9)) == "lease-lost"
    assert api.posted == []
    assert {"label": "buildfix.job=inv-1-run-1-attempt-1-baseline"} in docker.filters
    assert "kill c1" in docker.log and "remove c1" in docker.log


def test_transient_heartbeat_errors_are_tolerated() -> None:
    api = FakeApi()
    api.heartbeat_error = ApiError("503", transient=True)
    runner, _ = make(api, FakeExecutor(delay=0.08))
    assert runner.process(claim()) == "posted"


def test_result_post_is_retried() -> None:
    api = FakeApi()
    api.post_errors = [ApiError("502", transient=True), ApiError("timeout", transient=True)]
    runner, _ = make(api)
    assert runner.process(claim()) == "posted"
    assert len(api.posted) == 1


def test_result_post_gives_up_on_a_lost_lease() -> None:
    api = FakeApi()
    api.post_errors = [LeaseLost("410")]
    runner, _ = make(api)
    assert runner.process(claim()) == "lease-lost"


def test_rejected_result_is_dropped_not_retried() -> None:
    api = FakeApi()
    api.post_errors = [ApiError("400", transient=False), ApiError("never reached", transient=True)]
    runner, _ = make(api)
    assert runner.process(claim()) == "dropped"
    assert len(api.post_errors) == 1


def test_result_post_stops_retrying_after_the_deadline() -> None:
    api = FakeApi()
    api.post_errors = [ApiError("503", transient=True)] * 1000
    runner, _ = make(api, config=cfg(post_retry_seconds=0.1))
    began = time.monotonic()
    assert runner.process(claim()) == "dropped"
    assert time.monotonic() - began < 2


# --- the loop --------------------------------------------------------------------------------


def test_poll_once() -> None:
    api = FakeApi([claim(3)])
    runner, _ = make(api)
    assert runner.poll_once() is True
    assert runner.poll_once() is False
    assert [r for r, _ in api.posted] == [3]


def test_backoff_grows_and_is_capped() -> None:
    api = FakeApi([ApiError("503", transient=True)] * 6)
    runner, _ = make(api)
    waits: list[float] = []
    stop = threading.Event()

    def wait(seconds: float) -> bool:
        waits.append(seconds)
        if len(waits) >= 7:
            stop.set()
        return stop.is_set()

    runner.run(stop, wait=wait)
    assert waits[:6] == [0.02, 0.04, 0.08, 0.08, 0.08, 0.08]
    assert waits[6] == 0.01  # back to the normal poll once the API answers again


def test_fatal_errors_back_off_at_the_cap(caplog: pytest.LogCaptureFixture) -> None:
    api = FakeApi([ApiError("runner key rejected (401)", transient=False)] * 2)
    runner, _ = make(api)
    waits: list[float] = []
    stop = threading.Event()

    def wait(seconds: float) -> bool:
        waits.append(seconds)
        if len(waits) >= 2:
            stop.set()
        return stop.is_set()

    with caplog.at_level(logging.WARNING):
        runner.run(stop, wait=wait)
    assert waits == [0.08, 0.08]
    assert "401" in caplog.text


def test_concurrency_is_respected() -> None:
    api = FakeApi([claim(i) for i in range(1, 6)])
    ex = FakeExecutor()
    ex.release = threading.Event()
    runner, _ = make(api, ex, config=cfg(concurrency=2))
    stop = threading.Event()
    t = threading.Thread(target=runner.run, args=(stop,), daemon=True)
    t.start()
    deadline = time.monotonic() + 3
    while ex.active < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.1)
    assert ex.active == 2
    calls_while_full = api.claim_calls
    time.sleep(0.1)
    assert api.claim_calls == calls_while_full  # no claims while both slots are busy
    ex.release.set()
    while len(api.posted) < 5 and time.monotonic() < deadline + 3:
        time.sleep(0.01)
    stop.set()
    t.join(5)
    assert not t.is_alive()
    assert ex.max_active == 2
    assert sorted(r for r, _ in api.posted) == [1, 2, 3, 4, 5]


def test_stop_waits_for_running_jobs() -> None:
    api = FakeApi([claim(1)])
    ex = FakeExecutor(delay=0.2)
    runner, _ = make(api, ex)
    stop = threading.Event()
    t = threading.Thread(target=runner.run, args=(stop,), daemon=True)
    t.start()
    while not ex.jobs:
        time.sleep(0.01)
    stop.set()
    t.join(5)
    assert [r for r, _ in api.posted] == [1]  # finished and reported, not abandoned


def test_startup_sweep() -> None:
    runner, docker = make(FakeApi())
    assert runner.sweep() == 2
    assert docker.filters == [{"label": "buildfix.sandbox=1"}]
    assert docker.log == ["kill c1", "remove c1", "kill c2", "remove c2"]


def test_sweep_can_be_turned_off() -> None:
    runner, docker = make(FakeApi(), config=cfg(sweep=False))
    assert runner.sweep() == 0
    assert docker.filters == []


def test_secrets_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    api = FakeApi([claim(1), claim(2)])
    api.heartbeat_error = LeaseLost("gone")
    runner, _ = make(
        api,
        FakeExecutor(delay=0.05),
        download=downloader(error=DownloadError("archive download failed: HTTP 403")),
    )
    with caplog.at_level(logging.DEBUG):
        runner.poll_once()
        runner.process(claim(2))
    text = caplog.text
    assert LEASE not in text and "SECRETTOKEN" not in text and KEY not in text
    assert "run 1" in text


# --- M2: SIGTERM stops this runner's jobs at once and hands their runs back --------------------


def test_shutdown_kills_the_running_job_and_releases_its_lease() -> None:
    api = FakeApi()
    executor = FakeExecutor()
    executor.release = threading.Event()  # the job blocks until "its container is killed"
    runner, docker = make(api, executor)
    outcome: list[str] = []
    job = threading.Thread(target=lambda: outcome.append(runner.process(claim(1))))
    job.start()
    for _ in range(100):
        if executor.active:
            break
        time.sleep(0.01)
    assert runner.shutdown() == 1
    executor.release.set()
    job.join(5)
    assert outcome == ["released"]
    assert api.released == [1]
    assert api.posted == []  # never a result for a released run
    assert {"label": "buildfix.job=inv-1-run-1-attempt-1-baseline"} in docker.filters
    assert "kill c1" in docker.log


def test_shutdown_with_nothing_running() -> None:
    api = FakeApi()
    runner, docker = make(api)
    assert runner.shutdown() == 0
    assert api.released == [] and docker.log == []


@pytest.mark.parametrize("error", [LeaseLost("gone"), ApiError("down", transient=True)])
def test_a_failed_release_is_logged_not_raised(error: Exception) -> None:
    api = FakeApi()
    api.release_error = error
    executor = FakeExecutor()
    executor.release = threading.Event()
    runner, _ = make(api, executor)
    job = threading.Thread(target=runner.process, args=(claim(1),))
    job.start()
    for _ in range(100):
        if executor.active:
            break
        time.sleep(0.01)
    assert runner.shutdown() == 1
    executor.release.set()
    job.join(5)
    assert api.posted == []  # lease expiry re-queues it if the release didn't arrive


def test_a_claim_that_arrives_while_stopping_is_handed_back_unrun() -> None:
    api = FakeApi()
    executor = FakeExecutor()
    runner, _ = make(api, executor)
    runner.shutdown()
    assert runner.process(claim(1)) == "released"
    assert executor.jobs == [] and api.released == [1] and api.posted == []


def test_stop_then_shutdown_ends_the_loop_quickly() -> None:
    api = FakeApi([claim(1)])
    executor = FakeExecutor()
    executor.release = threading.Event()
    runner, _ = make(api, executor)
    stop = threading.Event()
    loop = threading.Thread(target=runner.run, args=(stop,))
    loop.start()
    for _ in range(200):
        if executor.active:
            break
        time.sleep(0.01)
    started = time.monotonic()
    stop.set()
    runner.shutdown()
    executor.release.set()
    loop.join(5)
    assert not loop.is_alive() and time.monotonic() - started < 2
    assert api.released == [1] and api.posted == []


# --- L2: a revoked key stops the job it was running ----------------------------------------------


def test_a_rejected_key_during_a_heartbeat_stops_the_job() -> None:
    api = FakeApi()
    api.heartbeat_error = KeyRejected("heartbeat: runner key rejected (401)", transient=False)
    executor = FakeExecutor(delay=0.2)
    runner, docker = make(api, executor)
    assert runner.process(claim(1)) == "lease-lost"
    assert api.posted == []
    assert "kill c1" in docker.log
