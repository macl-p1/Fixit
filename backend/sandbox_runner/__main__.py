"""``python -m sandbox_runner``: run jobs from the app's job API on this sandbox host.

--check-config   validate the environment (no app secrets present, key readable) and exit
--once           claim and run at most one job, then exit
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
    args = parser.parse_args(argv)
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
    from .runner import Runner

    executor = DockerExecutor()
    try:
        executor.preflight()  # network, proxy and runtime checks: fail fast, fail closed
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("sandbox_runner").error("preflight failed: %s", exc)
        return 3
    runner = Runner(config, RunnerApi(config.api_url, config.key), executor)
    runner.sweep()
    logging.getLogger("sandbox_runner").info(
        "ready: api %s, concurrency %d, runtime %s",
        config.api_url,
        config.concurrency,
        executor.limits.runtime,
    )
    stop = threading.Event()

    def _stop(signum: int, frame: Any) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    if args.once:
        runner.poll_once()
    else:
        runner.run(stop)
    return 0


if __name__ == "__main__":
    sys.exit(main())
