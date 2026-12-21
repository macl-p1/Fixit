"""Phase 6.3: sandbox-runner's healthcheck (`python -m sandbox_runner --health`).

The runner loop stamps a small health file on every pass, and every successful API call
(claim, lease heartbeat, result post) stamps "API OK". The healthcheck is unhealthy when the
file is missing or malformed, the loop has stalled, or the API hasn't answered for too long.
It needs no key, no Docker and no Django: Docker runs it every 30 s.
"""

import json
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from sandbox_runner.__main__ import main
from sandbox_runner.api import ApiError
from sandbox_runner.config import ConfigError, load_config
from sandbox_runner.health import Health, check
from sandbox_runner.runner import Runner
from tests.runner.test_runner import KEY, FakeApi, FakeDocker, FakeExecutor, cfg, claim, downloader


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def health(tmp_path: Path, clock: Clock, **changes: Any) -> Health:
    return Health(tmp_path / "health.json", replace(cfg(), **changes), clock=clock)


# --- the file and the check ------------------------------------------------------------------


def test_a_fresh_start_is_healthy(tmp_path: Path) -> None:
    clock = Clock()
    h = health(tmp_path, clock)
    h.start()
    assert check(h.path, now=clock()) == (True, "ok")


def test_a_missing_file_is_unhealthy(tmp_path: Path) -> None:
    ok, reason = check(tmp_path / "nope.json", now=0)
    assert not ok and "not started" in reason


@pytest.mark.parametrize("body", ["", "{", "[]", '{"loop": "x"}', '{"loop": 1}'])
def test_a_malformed_file_is_unhealthy(tmp_path: Path, body: str) -> None:
    path = tmp_path / "health.json"
    path.write_text(body)
    ok, reason = check(path, now=10)
    assert not ok and "malformed" in reason


def test_a_stalled_loop_is_unhealthy(tmp_path: Path) -> None:
    clock = Clock()
    h = health(tmp_path, clock, poll_seconds=5, max_backoff_seconds=60)
    h.start()
    h.api_ok()
    limit = 3 * 60 + 30
    clock.now += limit - 1
    h.api_ok()  # the API answers (e.g. a job thread's heartbeat), but the loop is stuck
    assert check(h.path, now=clock())[0]
    clock.now += 2
    h.api_ok()
    ok, reason = check(h.path, now=clock())
    assert not ok and "loop stalled" in reason


def test_an_unreachable_api_is_unhealthy_after_its_limit(tmp_path: Path) -> None:
    clock = Clock()
    h = health(tmp_path, clock, max_backoff_seconds=60)
    h.start()
    h.api_ok()
    for _ in range(6):  # the loop keeps going (backing off), the API never answers
        clock.now += 60
        h.loop()
    ok, reason = check(h.path, now=clock())
    assert not ok and "API unreachable" in reason


def test_an_api_never_reached_since_start_is_unhealthy_after_the_limit(tmp_path: Path) -> None:
    clock = Clock()
    h = health(tmp_path, clock)
    h.start()
    clock.now += 299
    h.loop()
    assert check(h.path, now=clock())[0]  # grace period: the API may still be starting
    clock.now += 2
    h.loop()
    ok, reason = check(h.path, now=clock())
    assert not ok and "API unreachable" in reason


def test_a_restart_resets_old_timestamps(tmp_path: Path) -> None:
    clock = Clock()
    health(tmp_path, clock).start()
    clock.now += 10_000  # the container stopped long ago and is restarting
    h = health(tmp_path, clock)
    h.start()
    assert check(h.path, now=clock()) == (True, "ok")


def test_writes_are_atomic_and_hold_no_secrets(tmp_path: Path) -> None:
    clock = Clock()
    h = health(tmp_path, clock)
    h.start()
    h.api_ok()
    data = json.loads(h.path.read_text())
    assert set(data) == {"started", "loop", "api_ok", "max_loop_age", "max_api_age"}
    assert KEY not in h.path.read_text()
    assert list(tmp_path.iterdir()) == [h.path]  # no temp files left behind


def test_thresholds_follow_the_runner_settings(tmp_path: Path) -> None:
    data_for = {}
    for backoff in (1, 60, 900):
        h = health(tmp_path, Clock(), poll_seconds=5, max_backoff_seconds=backoff)
        h.start()
        data_for[backoff] = json.loads(h.path.read_text())
    assert data_for[60]["max_loop_age"] == 3 * 60 + 30
    assert data_for[1]["max_loop_age"] == 3 * 5 + 30  # poll is the longer wait
    assert data_for[1]["max_api_age"] == 300
    assert data_for[900]["max_api_age"] == 3 * 900  # never shorter than the backoff allows


def test_the_check_ignores_absurd_thresholds_in_the_file(tmp_path: Path) -> None:
    path = tmp_path / "health.json"
    path.write_text(
        json.dumps(
            {"started": 0, "loop": 0, "api_ok": 0, "max_loop_age": 1e12, "max_api_age": 1e12}
        )
    )
    ok, _ = check(path, now=100_000)
    assert not ok


# --- the runner stamps it ---------------------------------------------------------------------


def run_loop(tmp_path: Path, api: FakeApi, seconds: float = 0.3) -> Health:
    config = cfg()
    h = Health(tmp_path / "health.json", config)
    runner = Runner(
        config, api, FakeExecutor(), docker=FakeDocker(), download=downloader(), health=h
    )
    h.start()
    stop = threading.Event()
    timer = threading.Timer(seconds, stop.set)
    timer.start()
    runner.run(stop)
    timer.cancel()
    return h


def test_the_loop_and_successful_claims_keep_it_healthy(tmp_path: Path) -> None:
    h = run_loop(tmp_path, FakeApi([claim(1)]))
    data = json.loads(h.path.read_text())
    assert data["loop"] > data["started"]
    assert data["api_ok"] is not None and data["api_ok"] >= data["started"]
    assert check(h.path)[0]


def test_failed_claims_do_not_count_as_api_ok(tmp_path: Path) -> None:
    api = FakeApi([ApiError("down", transient=True)] * 1000)
    h = run_loop(tmp_path, api)
    data = json.loads(h.path.read_text())
    assert data["api_ok"] is None
    assert data["loop"] > data["started"]


def test_job_heartbeats_count_as_api_ok(tmp_path: Path) -> None:
    config = cfg()
    h = Health(tmp_path / "health.json", config)
    h.start()
    api = FakeApi()
    runner = Runner(
        config, api, FakeExecutor(delay=0.1), docker=FakeDocker(), download=downloader(), health=h
    )
    runner.process(claim(1))
    assert api.beats and api.posted
    assert json.loads(h.path.read_text())["api_ok"] is not None


def test_the_runner_works_without_a_health_file(tmp_path: Path) -> None:
    api = FakeApi([claim(1)])
    Runner(cfg(), api, FakeExecutor(), docker=FakeDocker(), download=downloader()).poll_once()
    assert api.posted


# --- configuration and the CLI ---------------------------------------------------------------


BASE_ENV = {
    "BUILDFIX_API_URL": "https://api.example.test",
    "BUILDFIX_RUNNER_KEY": KEY,
    "SANDBOX_RUNTIME": "runsc",
    "SANDBOX_REQUIRED_RUNTIME": "runsc",
}


def test_health_file_defaults_to_tmp_and_must_be_absolute() -> None:
    assert load_config(BASE_ENV).health_file == "/tmp/buildfix-runner-health.json"
    env = {**BASE_ENV, "BUILDFIX_RUNNER_HEALTH_FILE": "relative.json"}
    with pytest.raises(ConfigError, match="BUILDFIX_RUNNER_HEALTH_FILE"):
        load_config(env)


def test_cli_health_needs_no_key_or_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "health.json"
    for name in ("BUILDFIX_RUNNER_KEY", "BUILDFIX_API_URL", "DJANGO_SETTINGS_MODULE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BUILDFIX_RUNNER_HEALTH_FILE", str(path))
    assert main(["--health"]) == 1
    assert "not started" in capsys.readouterr().err
    Health(path, cfg()).start()
    Health(path, cfg()).api_ok()
    assert main(["--health"]) == 0
    assert "ok" in capsys.readouterr().out
