"""``python -m sandbox_runner``: run jobs from the app's job API on this sandbox host.

--check-config   validate the environment (no app secrets present, key readable) and exit
--once           claim and run at most one job, then exit
--health         Docker's healthcheck: is the running runner's loop alive and the API answering?
                 Reads only the health file (BUILDFIX_RUNNER_HEALTH_FILE); needs no key.
"""

import argparse
import logging
import os
import signal
import sys
import threading
from typing import Any

from .config import RUNNER_SETTINGS, ConfigError, load_config


def configure_django() -> None:
    """The executor reads its limits from Django settings: point them at the runner's own
    settings (no database, no app secrets). Never the app's settings."""
    os.environ["DJANGO_SETTINGS_MODULE"] = RUNNER_SETTINGS


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sandbox-runner")
    parser.add_argument("--check-config", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--health", action="store_true")
    args = parser.parse_args(argv)
    if args.health:
        from .health import DEFAULT_PATH, check

        ok, reason = check(os.environ.get("BUILDFIX_RUNNER_HEALTH_FILE") or DEFAULT_PATH)
        print(reason, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1
    try:
        config = load_config(os.environ)
    except ConfigError as exc:
        print(f"sandbox-runner: {exc}", file=sys.stderr)  # noqa: T201
        return 2
    if args.check_config:
        print(  # noqa: T201
            f"config ok: api {config.api_url}, concurrency {config.concurrency}, "
            f"archive origins {', '.join(config.archive_origins)}"
        )
        return 0

    configure_django()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    from apps.sandbox_service.executor import DockerExecutor

    from .api import RunnerApi
    from .health import Health
    from .runner import Runner

    executor = DockerExecutor()
    try:
        executor.preflight()  # network, proxy and runtime checks: fail fast, fail closed
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("sandbox_runner").error("preflight failed: %s", exc)
        return 3
    health = Health(config.health_file, config)
    runner = Runner(config, RunnerApi(config.api_url, config.key), executor, health=health)
    runner.sweep()
    health.start()
    logging.getLogger("sandbox_runner").info(
        "ready: api %s, concurrency %d, runtime %s",
        config.api_url,
        config.concurrency,
        executor.limits.runtime,
    )
    stop = threading.Event()

    def _stop(signum: int, frame: Any) -> None:
        # M2: don't wait for running jobs (a run can take ~14 minutes, the stop grace period is
        # far shorter): kill their containers now and hand their runs back to the queue.
        stop.set()
        threading.Thread(target=runner.shutdown, name="shutdown").start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    if args.once:
        runner.poll_once()
    else:
        runner.run(stop)
    return 0


if __name__ == "__main__":
    sys.exit(main())
