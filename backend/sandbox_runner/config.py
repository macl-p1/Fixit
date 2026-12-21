"""sandbox-runner configuration, from the environment, failing closed.

The runner's only secret is its runner key (``BUILDFIX_RUNNER_KEY_FILE``, mode 0600, or
``BUILDFIX_RUNNER_KEY``). It refuses to start if the environment holds anything that belongs
to the app side: database, Redis/Celery, OpenAI, GitHub, Django or AWS settings, or anything
named like a secret. Errors name the variables, never their values.
"""

import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

ALLOWED_SECRET_NAMES = {"BUILDFIX_RUNNER_KEY", "BUILDFIX_RUNNER_KEY_FILE"}
FORBIDDEN_NAMES = {
    "DATABASE_URL",
    "REDIS_URL",
    "SMEE_URL",
    "PGPASSWORD",
    "PGPASSFILE",
    "PGHOST",
    "PGUSER",
    "PGDATABASE",
    "PGSERVICE",
}
FORBIDDEN_PREFIXES = (
    "DATABASE_",
    "POSTGRES_",
    "REDIS_",
    "CELERY_",
    "OPENAI_",
    "ANTHROPIC_",
    "GITHUB_",
    "DJANGO_",
    "AWS_",
    "SANDBOX_DB_",
    "SMEE_",
)
SECRET_LIKE = re.compile(
    r"SECRET|PASSWORD|PASSWD|TOKEN|API_KEY|PRIVATE_KEY|CREDENTIAL|ACCESS_KEY", re.IGNORECASE
)
RUNNER_SETTINGS = "sandbox_runner.settings"
_KEY = re.compile(r"^[0-9a-f]{16}\.[A-Za-z0-9_-]{43,128}$")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class RunnerConfig:
    api_url: str
    key: str = field(repr=False)
    archive_origins: tuple[str, ...]
    concurrency: int = 1
    poll_seconds: float = 5.0
    max_backoff_seconds: float = 60.0
    heartbeat_seconds: float = 60.0
    max_archive_bytes: int = 400 * 1024 * 1024
    post_retry_seconds: float = 300.0
    sweep: bool = True
    allow_http: bool = False
    health_file: str = "/tmp/buildfix-runner-health.json"  # noqa: S108 - private tmpfs


def forbidden_env(environ: Mapping[str, str]) -> list[str]:
    bad = []
    for name in sorted(environ):
        upper = name.upper()
        if upper in ALLOWED_SECRET_NAMES:
            continue
        if upper == "DJANGO_SETTINGS_MODULE" and environ[name] == RUNNER_SETTINGS:
            continue
        if (
            upper in FORBIDDEN_NAMES
            or upper.startswith(FORBIDDEN_PREFIXES)
            or SECRET_LIKE.search(upper)
        ):
            bad.append(name)
    return bad


def _flag(environ: Mapping[str, str], name: str, default: bool) -> bool:
    raw = environ.get(name)
    if raw is None or raw == "":
        return default
    if raw not in ("0", "1"):
        raise ConfigError(f"{name} must be 0 or 1")
    return raw == "1"


def _number(environ: Mapping[str, str], name: str, default: float, lo: float, hi: float) -> float:
    raw = environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number") from None
    if not lo <= value <= hi:
        raise ConfigError(f"{name} must be between {lo:g} and {hi:g}")
    return value


def _origin(url: str, what: str, allow_http: bool, *, path_ok: bool) -> str:
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        raise ConfigError(f"{what} is not a valid URL") from None
    schemes = ("https", "http") if allow_http else ("https",)
    if parts.scheme not in schemes:
        raise ConfigError(
            f"{what} must use https"
            + ("" if allow_http else " (http only with BUILDFIX_RUNNER_ALLOW_HTTP=1 in dev)")
        )
    if not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ConfigError(f"{what} must be a plain origin (no user info, query or fragment)")
    if not path_ok and parts.path not in ("", "/"):
        raise ConfigError(f"{what} must be an origin, without a path")
    host = parts.hostname if port is None else f"{parts.hostname}:{port}"
    return f"{parts.scheme}://{host}"


def _read_key(environ: Mapping[str, str]) -> str:
    path = environ.get("BUILDFIX_RUNNER_KEY_FILE")
    if path:
        file = Path(path)
        try:
            mode = file.stat().st_mode
            if mode & (stat.S_IRWXG | stat.S_IRWXO):
                raise ConfigError("runner key file permissions must be 0600 or stricter")
            key = file.read_text().strip()
        except OSError:
            raise ConfigError("runner key file can't be read") from None
    else:
        key = environ.get("BUILDFIX_RUNNER_KEY", "").strip()
    if not _KEY.match(key):
        raise ConfigError(
            "runner key missing or malformed (BUILDFIX_RUNNER_KEY_FILE or BUILDFIX_RUNNER_KEY)"
        )
    return key


def _health_file(environ: Mapping[str, str]) -> str:
    path = environ.get("BUILDFIX_RUNNER_HEALTH_FILE") or "/tmp/buildfix-runner-health.json"  # noqa: S108
    if not path.startswith("/") or "\x00" in path:
        raise ConfigError("BUILDFIX_RUNNER_HEALTH_FILE must be an absolute path")
    return path


def load_config(environ: Mapping[str, str]) -> RunnerConfig:
    bad = forbidden_env(environ)
    if bad:
        raise ConfigError(
            "refusing to start: app-side or secret environment variables are set: " + ", ".join(bad)
        )
    allow_http = _flag(environ, "BUILDFIX_RUNNER_ALLOW_HTTP", False)
    raw_api = environ.get("BUILDFIX_API_URL", "")
    if not raw_api:
        raise ConfigError("BUILDFIX_API_URL is required")
    api_url = _origin(raw_api, "API URL", allow_http, path_ok=False)
    key = _read_key(environ)
    if not allow_http:
        # L1: outside dev http mode this is a production runner, and production runs sandbox
        # containers only under gVisor. The executor then refuses runs unless runsc is
        # registered with Docker; this refuses to start with anything else configured.
        for name in ("SANDBOX_RUNTIME", "SANDBOX_REQUIRED_RUNTIME"):
            if environ.get(name) != "runsc":
                raise ConfigError(
                    f"{name} must be runsc outside dev http mode (BUILDFIX_RUNNER_ALLOW_HTTP=1)"
                )
    raw_origins = environ.get("BUILDFIX_ARCHIVE_ORIGINS", "")
    origins = tuple(
        _origin(o, "archive origin", allow_http, path_ok=False)
        for o in raw_origins.split(",")
        if o.strip()
    ) or (api_url,)
    concurrency = _number(environ, "BUILDFIX_RUNNER_CONCURRENCY", 1, 1, 8)
    if concurrency != int(concurrency):
        raise ConfigError("BUILDFIX_RUNNER_CONCURRENCY must be a whole number")
    return RunnerConfig(
        api_url=api_url,
        key=key,
        archive_origins=origins,
        concurrency=int(concurrency),
        poll_seconds=_number(environ, "BUILDFIX_RUNNER_POLL_SECONDS", 5, 0.5, 300),
        max_backoff_seconds=_number(environ, "BUILDFIX_RUNNER_MAX_BACKOFF_SECONDS", 60, 1, 900),
        # Must stay well under the server's lease (SANDBOX_LEASE_SECONDS, 300 by default).
        heartbeat_seconds=_number(environ, "BUILDFIX_RUNNER_HEARTBEAT_SECONDS", 60, 5, 240),
        max_archive_bytes=int(
            _number(environ, "BUILDFIX_RUNNER_MAX_ARCHIVE_BYTES", 400 * 1024 * 1024, 1024, 2**33)
        ),
        post_retry_seconds=_number(environ, "BUILDFIX_RUNNER_POST_RETRY_SECONDS", 300, 1, 3600),
        sweep=_flag(environ, "BUILDFIX_RUNNER_SWEEP", True),
        allow_http=allow_http,
        health_file=_health_file(environ),
    )
