"""The sandbox-runner loop (Phase 6.3 S4).

Per job: start heartbeating the lease, download the archive and verify it against the claim
(nothing runs on a bad archive: that is reported as a setup error), run it with the
unchanged executor, then post the result, retrying transient failures until
``post_retry_seconds`` runs out. If the server says the lease is gone, the job's containers
are stopped and nothing is posted: the app has already re-queued or failed the run.

Between jobs: claim only while fewer than ``concurrency`` jobs are running, wait
``poll_seconds`` when there is nothing to do, back off exponentially (to
``max_backoff_seconds``) on errors, and on stop finish the running jobs before returning.

Only run IDs and labels are logged: never the runner key, a lease or an archive URL.
"""

import concurrent.futures
import contextlib
import logging
import threading
import time
from collections.abc import Callable
from typing import Any, Protocol

from apps.sandbox_service.archive_download import DownloadError, download_archive
from apps.sandbox_service.executor import SandboxJob, SandboxResult
from apps.sandbox_service.result_schema import result_payload

from .api import ApiError, Claim, LeaseLost
from .config import RunnerConfig
from .health import Health

logger = logging.getLogger("sandbox_runner")


class Api(Protocol):
    def claim(self) -> Claim | None: ...
    def heartbeat(self, claim: Claim) -> None: ...
    def post_result(self, claim: Claim, payload: dict[str, Any]) -> str: ...


class Executor(Protocol):
    def run(self, job: SandboxJob) -> SandboxResult: ...


class Runner:
    def __init__(
        self,
        config: RunnerConfig,
        api: Api,
        executor: Executor,
        *,
        docker: Any = None,
        download: Callable[..., bytes] = download_archive,
        health: Health | None = None,
    ) -> None:
        self.config = config
        self.api = api
        self.executor = executor
        self.docker = docker if docker is not None else getattr(executor, "client", None)
        self.download = download
        self.health = health

    def _api_ok(self) -> None:
        if self.health is not None:
            self.health.api_ok()

    # --- containers -------------------------------------------------------------------------

    def _remove(self, filters: dict[str, str]) -> int:
        if self.docker is None:
            return 0
        removed = 0
        for container in self.docker.containers.list(all=True, filters=filters):
            with contextlib.suppress(Exception):
                container.kill()
            with contextlib.suppress(Exception):
                container.remove(force=True)
            removed += 1
        return removed

    def sweep(self) -> int:
        """At startup: remove sandbox containers left by a crashed runner. The sandbox host's
        Docker daemon runs nothing else that carries the label."""
        if not self.config.sweep:
            return 0
        removed = self._remove({"label": "buildfix.sandbox=1"})
        if removed:
            logger.warning("startup sweep removed %d leftover sandbox container(s)", removed)
        return removed

    def _abort(self, label: str) -> None:
        self._remove({"label": f"buildfix.job={label}"})

    # --- one job ----------------------------------------------------------------------------

    def _heartbeat(self, claim: Claim, done: threading.Event, lost: threading.Event) -> None:
        while not done.wait(self.config.heartbeat_seconds):
            try:
                self.api.heartbeat(claim)
                self._api_ok()
            except LeaseLost:
                logger.warning("run %s: lease lost; stopping its containers", claim.run_id)
                lost.set()
                self._abort(claim.label)
                return
            except ApiError as exc:
                logger.warning("run %s: heartbeat failed: %s", claim.run_id, exc)
            except Exception:  # noqa: BLE001 - keep beating; the lease decides
                logger.warning("run %s: heartbeat error", claim.run_id)

    def _execute(self, claim: Claim) -> SandboxResult:
        try:
            data = self.download(
                claim.archive_url,
                sha256=claim.archive_sha256,
                size=claim.archive_size_bytes,
                allowed_origins=self.config.archive_origins,
                max_bytes=self.config.max_archive_bytes,
            )
        except DownloadError as exc:  # messages never contain the URL
            logger.warning("run %s: %s", claim.run_id, exc)
            return SandboxResult(phase="setup", error=f"archive download failed: {exc}")
        job = SandboxJob(
            archive=data,
            check=claim.check,
            install=claim.install,
            label=claim.label,
            known_failures=claim.known_failures,
        )
        try:
            return self.executor.run(job)
        except Exception as exc:
            logger.exception("run %s: executor crashed", claim.run_id)
            return SandboxResult(phase="setup", error=f"runner error: {type(exc).__name__}")

    def _post(self, claim: Claim, result: SandboxResult) -> str:
        payload = result_payload(result)
        deadline = time.monotonic() + self.config.post_retry_seconds
        delay = self.config.poll_seconds
        while True:
            try:
                status = self.api.post_result(claim, payload)
            except LeaseLost:
                logger.warning("run %s: lease gone before the result was accepted", claim.run_id)
                return "lease-lost"
            except ApiError as exc:
                if not exc.transient or time.monotonic() + delay > deadline:
                    logger.error("run %s: result not delivered: %s", claim.run_id, exc)
                    return "dropped"
                logger.warning("run %s: posting the result failed, retrying: %s", claim.run_id, exc)
                time.sleep(delay)
                delay = min(delay * 2, self.config.max_backoff_seconds)
                continue
            self._api_ok()
            logger.info("run %s: result accepted (%s)", claim.run_id, status)
            return "posted"

    def process(self, claim: Claim) -> str:
        """Run one claimed job: "posted", "lease-lost" or "dropped"."""
        logger.info("run %s: claimed (%s)", claim.run_id, claim.label)
        done, lost = threading.Event(), threading.Event()
        beat = threading.Thread(
            target=self._heartbeat, args=(claim, done, lost), name=f"heartbeat-{claim.run_id}"
        )
        beat.start()
        try:
            result = self._execute(claim)
        finally:
            done.set()
            beat.join()
        if lost.is_set():
            return "lease-lost"
        return self._post(claim, result)

    # --- the loop ---------------------------------------------------------------------------

    def poll_once(self) -> bool:
        claim = self.api.claim()
        self._api_ok()
        if claim is None:
            return False
        self.process(claim)
        return True

    def run(self, stop: threading.Event, wait: Callable[[float], bool] | None = None) -> None:
        wait = wait or stop.wait
        failures = 0
        running: set[concurrent.futures.Future[str]] = set()
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=self.config.concurrency, thread_name_prefix="sandbox-job"
        ) as pool:
            while not stop.is_set():
                if self.health is not None:
                    self.health.loop()
                running = {f for f in running if not f.done()}
                if len(running) >= self.config.concurrency:
                    concurrent.futures.wait(
                        running,
                        timeout=self.config.poll_seconds,
                        return_when=concurrent.futures.FIRST_COMPLETED,
                    )
                    continue
                try:
                    claim = self.api.claim()
                except ApiError as exc:
                    failures += 1
                    delay = (
                        min(self.config.poll_seconds * 2**failures, self.config.max_backoff_seconds)
                        if exc.transient
                        else self.config.max_backoff_seconds
                    )
                    logger.warning("claim failed (%s); next try in %.1fs", exc, delay)
                    if wait(delay):
                        break
                    continue
                failures = 0
                self._api_ok()
                if claim is None:
                    if wait(self.config.poll_seconds):
                        break
                    continue
                running.add(pool.submit(self.process, claim))
            # Leaving the with-block waits for running jobs to finish and report.
