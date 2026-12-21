"""Phase 6.3 S4: sandbox-runner configuration. The runner holds one secret, its runner key,
and refuses to start if the environment carries anything else secret or app-side: database,
Redis/Celery, OpenAI, GitHub, Django or AWS credentials. Names are reported, values never."""

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from sandbox_runner.config import ConfigError, forbidden_env, load_config

KEY = "0123456789abcdef." + "s" * 43
BACKEND = Path(__file__).resolve().parents[2]


def env(**extra: str) -> dict[str, str]:
    base = {
        "BUILDFIX_API_URL": "https://api.example.test",
        "BUILDFIX_RUNNER_KEY": KEY,
        "SANDBOX_RUNTIME": "runsc",
        "SANDBOX_REQUIRED_RUNTIME": "runsc",
    }
    base.update(extra)
    return base


def test_minimal_config() -> None:
    cfg = load_config(env())
    assert cfg.api_url == "https://api.example.test"
    assert cfg.archive_origins == ("https://api.example.test",)
    assert cfg.concurrency == 1
    assert cfg.heartbeat_seconds == 60
    assert cfg.sweep is True
    assert KEY not in repr(cfg)  # the key never shows up in logs or tracebacks


def test_key_from_a_file(tmp_path: Path) -> None:
    path = tmp_path / "key"
    path.write_text(KEY + "\n")
    path.chmod(stat.S_IRUSR)
    e = env(BUILDFIX_RUNNER_KEY_FILE=str(path))
    del e["BUILDFIX_RUNNER_KEY"]
    assert load_config(e).key == KEY


def test_key_file_readable_by_others_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "key"
    path.write_text(KEY)
    path.chmod(0o644)
    e = env(BUILDFIX_RUNNER_KEY_FILE=str(path))
    del e["BUILDFIX_RUNNER_KEY"]
    with pytest.raises(ConfigError, match="permissions"):
        load_config(e)


@pytest.mark.parametrize(
    "name",
    [
        "DATABASE_URL",
        "REDIS_URL",
        "CELERY_BROKER_URL",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GITHUB_APP_PRIVATE_KEY",
        "GITHUB_APP_ID",
        "GITHUB_WEBHOOK_SECRET",
        "GITHUB_TOKEN",
        "DJANGO_SECRET_KEY",
        "POSTGRES_PASSWORD",
        "PGPASSWORD",
        "SANDBOX_DB_PASSWORD",
        "SANDBOX_WORKER_SECRET_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "SOMETHING_API_KEY",
        "MY_PASSWORD",
        "SMEE_URL",
    ],
)
def test_forbidden_env_refuses_and_never_shows_values(name: str) -> None:
    value = "super-secret-value-123"
    assert forbidden_env(env(**{name: value})) == [name]
    with pytest.raises(ConfigError) as info:
        load_config(env(**{name: value}))
    assert name in str(info.value) and value not in str(info.value)


def test_ordinary_env_is_fine() -> None:
    assert (
        forbidden_env(
            env(PATH="/usr/bin", HOME="/home/r", DOCKER_HOST="unix:///x", SANDBOX_RUNTIME="runsc")
        )
        == []
    )


@pytest.mark.parametrize(
    ("extra", "match"),
    [
        ({"BUILDFIX_API_URL": "http://api.example.test"}, "https"),
        ({"BUILDFIX_API_URL": "https://u:p@api.example.test"}, "API URL"),
        ({"BUILDFIX_API_URL": "https://api.example.test/?x=1"}, "API URL"),
        ({"BUILDFIX_API_URL": "ftp://api.example.test"}, "https"),
        ({"BUILDFIX_RUNNER_KEY": "nodot"}, "runner key"),
        ({"BUILDFIX_RUNNER_CONCURRENCY": "0"}, "CONCURRENCY"),
        ({"BUILDFIX_RUNNER_CONCURRENCY": "99"}, "CONCURRENCY"),
        ({"BUILDFIX_RUNNER_HEARTBEAT_SECONDS": "400"}, "HEARTBEAT"),
        ({"BUILDFIX_ARCHIVE_ORIGINS": "http://bucket.s3.example.test"}, "https"),
        ({"BUILDFIX_ARCHIVE_ORIGINS": "https://bucket.s3.example.test/path"}, "origin"),
    ],
)
def test_bad_values_refused(extra: dict[str, str], match: str) -> None:
    with pytest.raises(ConfigError, match=match):
        load_config(env(**extra))


def test_missing_api_url_or_key() -> None:
    with pytest.raises(ConfigError, match="BUILDFIX_API_URL"):
        load_config({"BUILDFIX_RUNNER_KEY": KEY})
    with pytest.raises(ConfigError, match="runner key"):
        load_config({"BUILDFIX_API_URL": "https://api.example.test"})


def test_http_only_with_the_dev_flag() -> None:
    cfg = load_config(env(BUILDFIX_API_URL="http://api:8000", BUILDFIX_RUNNER_ALLOW_HTTP="1"))
    assert cfg.api_url == "http://api:8000"
    assert cfg.archive_origins == ("http://api:8000",)


def test_archive_origins_list() -> None:
    cfg = load_config(
        env(
            BUILDFIX_ARCHIVE_ORIGINS="https://b.s3.eu-west-1.amazonaws.com, https://api.example.test"
        )
    )
    assert cfg.archive_origins == (
        "https://b.s3.eu-west-1.amazonaws.com",
        "https://api.example.test",
    )


def _run(args: list[str], extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    clean = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "/tmp")}
    clean.update(extra)
    return subprocess.run(
        [sys.executable, "-E", "-s", "-m", "sandbox_runner", *args],
        cwd=BACKEND,
        env=clean,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_cli_check_config_ok_without_app_settings() -> None:
    out = _run(["--check-config"], env())
    assert out.returncode == 0, out.stderr
    assert "config ok" in out.stdout
    assert KEY not in out.stdout + out.stderr


def test_cli_refuses_forbidden_env() -> None:
    out = _run(["--check-config"], env(OPENAI_API_KEY="sk-should-not-be-here-1234567890"))
    assert out.returncode == 2
    assert "OPENAI_API_KEY" in out.stderr
    assert "sk-should-not-be-here" not in out.stdout + out.stderr


def test_runner_never_loads_the_database_layer() -> None:
    code = (
        "import sys, sandbox_runner.runner, sandbox_runner.__main__ as m; "
        "from apps.sandbox_service.executor import SandboxLimits; "
        "m.configure_django(); SandboxLimits.from_settings(); "
        "bad = sorted(n for n in sys.modules if n.startswith(('django.db', 'celery', 'apps.investigations', 'apps.agent_service.nodes', 'openai', 'boto3'))); "
        "print(bad)"
    )
    clean = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "/tmp")}
    out = subprocess.run(
        [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(BACKEND)!r}); {code}"],
        env=clean,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]"


# --- L1: production mode requires gVisor -------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"SANDBOX_RUNTIME": None, "SANDBOX_REQUIRED_RUNTIME": None},
        {"SANDBOX_REQUIRED_RUNTIME": None},
        {"SANDBOX_RUNTIME": None},
        {"SANDBOX_REQUIRED_RUNTIME": ""},
        {"SANDBOX_RUNTIME": "runc", "SANDBOX_REQUIRED_RUNTIME": "runc"},
        {"SANDBOX_RUNTIME": "runc"},
        {"SANDBOX_REQUIRED_RUNTIME": "runc"},
        {"SANDBOX_RUNTIME": "RUNSC", "SANDBOX_REQUIRED_RUNTIME": "RUNSC"},
    ],
)
def test_production_mode_refuses_without_gvisor(changes: dict[str, str | None]) -> None:
    environ = env()
    for name, value in changes.items():
        if value is None:
            environ.pop(name, None)
        else:
            environ[name] = value
    with pytest.raises(ConfigError, match="runsc"):
        load_config(environ)


def test_production_mode_with_gvisor_is_accepted() -> None:
    assert load_config(env()).api_url == "https://api.example.test"


def test_dev_http_mode_keeps_runc_as_the_default() -> None:
    environ = env(BUILDFIX_API_URL="http://api:8000", BUILDFIX_RUNNER_ALLOW_HTTP="1")
    environ.pop("SANDBOX_RUNTIME")
    environ.pop("SANDBOX_REQUIRED_RUNTIME")
    assert load_config(environ).allow_http


def test_dev_http_mode_can_still_opt_into_gvisor() -> None:
    environ = env(BUILDFIX_API_URL="http://api:8000", BUILDFIX_RUNNER_ALLOW_HTTP="1")
    assert load_config(environ).allow_http  # runsc + required runsc, as `make up-gvisor` sets
