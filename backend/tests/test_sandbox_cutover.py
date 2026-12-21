"""Phase 6.3 S5: the dev stack runs sandbox jobs through sandbox-runner and the job API only.

The Celery sandbox worker, the ``sandbox`` queue and its restricted database role are gone.
sandbox-runner is the only service with the Docker socket, and its environment holds nothing
but its runner key and sandbox limits (no database, Redis, OpenAI, GitHub or Django secrets).
"""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from sandbox_runner.config import forbidden_env

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "infra" / "docker-compose.yml"


def compose() -> dict[str, Any]:
    data = yaml.safe_load(COMPOSE.read_text())
    assert isinstance(data, dict)
    return data


def services() -> dict[str, Any]:
    return compose()["services"]  # type: ignore[no-any-return]


def env_of(service: dict[str, Any]) -> dict[str, str]:
    env = service.get("environment") or {}
    if isinstance(env, list):
        env = dict(item.split("=", 1) for item in env)
    return {k: str(v) for k, v in env.items()}


def test_sandbox_worker_is_gone_and_runner_is_there() -> None:
    svc = services()
    assert "sandbox-worker" not in svc
    runner = svc["sandbox-runner"]
    assert runner["command"] == ["python", "-m", "sandbox_runner"]


def test_runner_env_holds_no_app_secrets() -> None:
    runner = services()["sandbox-runner"]
    env = env_of(runner)
    assert forbidden_env(env) == [], "the runner's environment would be refused"
    assert env["DJANGO_SETTINGS_MODULE"] == "sandbox_runner.settings"
    assert env["BUILDFIX_API_URL"] == "http://api:8000"
    for name in env:
        assert not name.startswith(("DATABASE", "REDIS", "OPENAI", "GITHUB", "POSTGRES", "AWS"))
    # Only the runner key file; never the app's .env.
    env_files = runner.get("env_file")
    paths = [e["path"] if isinstance(e, dict) else e for e in (env_files or [])]
    assert paths == ["../.runner.env"]
    assert "<<" not in runner  # doesn't inherit the backend template's DATABASE_URL etc.
    raw = COMPOSE.read_text()
    block = raw[raw.index("  sandbox-runner:") :]
    block = block[: block.index("\nvolumes:")] if "\nvolumes:" in block else block
    assert "*backend" not in block


def test_only_the_runner_has_the_docker_socket() -> None:
    with_socket = [
        name
        for name, svc in services().items()
        if any("docker.sock" in str(v) for v in svc.get("volumes") or [])
    ]
    assert with_socket == ["sandbox-runner"]


def test_runner_is_not_on_the_sandbox_network_and_needs_no_workspaces() -> None:
    runner = services()["sandbox-runner"]
    assert "sandbox" not in (runner.get("networks") or ["default"])
    assert not any("workspaces" in str(v) for v in runner.get("volumes") or [])


def test_app_side_serves_and_writes_the_archives() -> None:
    backend = compose()["x-backend"]
    env = env_of(backend)
    assert env["SHARED_WORKSPACE_DIR"] == "/workspaces"
    assert env["SANDBOX_ARCHIVE_BASE_URL"] == "http://api:8000"
    for name in ("api", "worker"):
        svc = services()[name]
        volumes = svc.get("volumes") or backend.get("volumes")
        assert any(str(v).startswith("workspaces:") for v in volumes), name


def test_no_service_consumes_a_sandbox_queue() -> None:
    for name, svc in services().items():
        command = (
            " ".join(svc.get("command") or [])
            if isinstance(svc.get("command"), list)
            else str(svc.get("command") or "")
        )
        assert not re.search(r"-Q\s+\S*sandbox", command), name


def test_celery_has_no_sandbox_queue_or_task() -> None:
    from config.celery import app

    assert [q.name for q in app.conf.task_queues] == ["agent"]
    assert "sandbox.*" not in (app.conf.task_routes or {})
    app.loader.import_default_modules()
    assert "sandbox.run_validation" not in app.tasks
    assert "sandbox.ping" not in app.tasks


def test_expired_leases_are_released_on_a_schedule() -> None:
    from config.celery import app

    entry = app.conf.beat_schedule["release-expired-sandbox-leases"]
    assert entry["task"] == "agent.release_expired_sandbox_leases"
    assert entry["schedule"] <= 60


@pytest.mark.django_db
def test_release_task_calls_the_lease_code(monkeypatch: pytest.MonkeyPatch) -> None:
    from apps.sandbox_service import leases
    from apps.sandbox_service.tasks import release_expired_sandbox_leases

    monkeypatch.setattr(leases, "release_expired_leases", lambda: 3)
    assert release_expired_sandbox_leases.delay().get() == 3


def test_agent_hands_runs_to_the_runner_without_a_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    from apps.agent_service import runner as agent_runner
    from apps.agent_service.sandbox_dispatch import RunnerSandbox

    monkeypatch.setattr(agent_runner.settings, "OPENAI_API_KEY", "sk-test-not-used-000000000000")
    import apps.github_integration.factory as github_factory

    monkeypatch.setattr(github_factory, "get_github_client", lambda: object())
    deps = agent_runner.default_deps()
    assert isinstance(deps.sandbox, RunnerSandbox)
    assert RunnerSandbox().submit(1, 1, 1) is None  # queued SandboxRun rows are the hand-off


def test_celery_sandbox_path_is_retired() -> None:
    import importlib

    import apps.agent_service.sandbox_dispatch as dispatch

    assert not hasattr(dispatch, "CelerySandbox")
    for gone in ("apps.sandbox_service.management.commands.setup_sandbox_db_role",):
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(gone)
    from django.conf import settings

    for name in ("SANDBOX_DB_USER", "SANDBOX_DB_PASSWORD", "SANDBOX_DISPATCH"):
        assert not hasattr(settings, name), name


def test_secrets_for_the_retired_worker_are_no_longer_generated() -> None:
    text = (ROOT / "scripts" / "gen_secrets.py").read_text()
    example = (ROOT / ".env.example").read_text()
    for name in ("SANDBOX_DB_PASSWORD", "SANDBOX_WORKER_SECRET_KEY", "SANDBOX_DISPATCH"):
        assert name not in text and name not in example


def test_runner_key_file_is_git_ignored() -> None:
    import subprocess

    out = subprocess.run(
        ["git", "check-ignore", "-q", ".runner.env"],
        cwd=ROOT,
        check=False,
    )
    assert out.returncode == 0
