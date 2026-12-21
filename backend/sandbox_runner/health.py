"""sandbox-runner liveness, for Docker's healthcheck (``python -m sandbox_runner --health``).

The runner loop stamps ``loop`` on every pass; every successful API call (claim, lease heartbeat,
result post) stamps ``api_ok``. The file also carries the limits the check applies, worked out
from the runner's own settings, so the check needs nothing but the file's path: no key, no
Docker, no Django. Unhealthy when the file is missing or malformed, when the loop hasn't
passed for ``max_loop_age`` seconds, or when the API hasn't answered for ``max_api_age``
seconds (since start, if it never answered). Stdlib only; never holds a secret.
"""

import json
import math
import os
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

from .config import RunnerConfig

DEFAULT_PATH = "/tmp/buildfix-runner-health.json"  # noqa: S108 - the runner's private tmpfs
MIN_API_AGE = 300.0
# Limits read back from the file are clamped: a corrupt file can't make a dead runner healthy.
_MAX_LIMIT = 3 * 3600.0


class Health:
    def __init__(
        self, path: str | Path, config: RunnerConfig, *, clock: Callable[[], float] = time.time
    ) -> None:
        self.path = Path(path)
        self.clock = clock
        longest_wait = max(config.poll_seconds, config.max_backoff_seconds)
        self.max_loop_age = 3 * longest_wait + 30
        self.max_api_age = max(MIN_API_AGE, 3 * config.max_backoff_seconds)
        self._lock = threading.Lock()
        self._state: dict[str, float | None] = {}

    def start(self) -> None:
        now = self.clock()
        with self._lock:
            self._state = {"started": now, "loop": now, "api_ok": None}
            self._write()

    def loop(self) -> None:
        self._stamp("loop")

    def api_ok(self) -> None:
        self._stamp("api_ok")

    def _stamp(self, field: str) -> None:
        with self._lock:
            if not self._state:
                return
            self._state[field] = self.clock()
            self._write()

    def _write(self) -> None:
        data = {**self._state, "max_loop_age": self.max_loop_age, "max_api_age": self.max_api_age}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".health-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


def _number(data: dict[str, object], key: str, *, optional: bool = False) -> float | None:
    value = data.get(key)
    if value is None and optional:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError(key)
    return float(value)


def check(path: str | Path, now: float | None = None) -> tuple[bool, str]:
    now = time.time() if now is None else now
    try:
        raw = Path(path).read_text()
    except FileNotFoundError:
        return False, "not started (no health file)"
    except OSError:
        return False, "health file unreadable"
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("not an object")
        started = _number(data, "started")
        loop = _number(data, "loop")
        api_ok = _number(data, "api_ok", optional=True)
        max_loop = min(_number(data, "max_loop_age") or 0.0, _MAX_LIMIT)
        max_api = min(_number(data, "max_api_age") or 0.0, _MAX_LIMIT)
    except ValueError:
        return False, "health file malformed"
    assert started is not None and loop is not None  # noqa: S101 - narrowed by _number
    if now - loop > max_loop:
        return False, f"loop stalled for {now - loop:.0f}s"
    last_api = api_ok if api_ok is not None else started
    if now - last_api > max_api:
        return False, f"API unreachable for {now - last_api:.0f}s"
    return True, "ok"
