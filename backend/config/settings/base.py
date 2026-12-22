"""Settings shared by every environment. Values come from env vars (see .env.example)."""

from pathlib import Path

import django_stubs_ext
import environ
from django.core.exceptions import ImproperlyConfigured

# Lets generic Django classes (e.g. ModelAdmin[User]) be subscripted at runtime.
django_stubs_ext.monkeypatch()

BASE_DIR = Path(__file__).resolve().parent.parent.parent

env = environ.Env()
environ.Env.read_env(BASE_DIR.parent / ".env", overwrite=False)

SECRET_KEY = env("DJANGO_SECRET_KEY")
DEBUG = env.bool("DJANGO_DEBUG", default=False)
ALLOWED_HOSTS: list[str] = env.list("DJANGO_ALLOWED_HOSTS", default=[])

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "drf_spectacular",
    "apps.core",
    "apps.accounts",
    "apps.organizations",
    "apps.github_integration",
    "apps.repositories",
    "apps.investigations",
    "apps.pull_requests",
    "apps.agent_service",
    "apps.sandbox_service",
    "apps.llm_keys",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

DATABASES = {"default": env.db("DATABASE_URL")}
DATABASES["default"]["CONN_MAX_AGE"] = env.int("DB_CONN_MAX_AGE", default=60)

# Custom user model is set before the first migration (Django can't switch later).
AUTH_USER_MODEL = "accounts.User"

PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
]
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Who may create an account: open | invite (single-use invitations) | closed.
REGISTRATION_MODE = env("REGISTRATION_MODE", default="invite")

# Failed logins per email before that email is locked out for the window (any client IP).
LOGIN_FAILURE_LIMIT = env.int("LOGIN_FAILURE_LIMIT", default=10)
LOGIN_FAILURE_WINDOW = env.int("LOGIN_FAILURE_WINDOW", default=15 * 60)
# Failures for one email from any IP before it locks everywhere (audit_1 L3).
LOGIN_FAILURE_GLOBAL_LIMIT = env.int("LOGIN_FAILURE_GLOBAL_LIMIT", default=50)

# Client IP for rate limits (apps/core/client_ip.py). X-Forwarded-For is used only when the
# direct peer is in TRUSTED_PROXY_NETWORKS, and then the entry TRUSTED_PROXY_COUNT from the
# right (the address the outermost trusted proxy saw). 0 = always the socket address.
TRUSTED_PROXY_COUNT = env.int("TRUSTED_PROXY_COUNT", default=0)
TRUSTED_PROXY_NETWORKS: list[str] = env.list("TRUSTED_PROXY_NETWORKS", default=[])

# Django admin: off unless enabled (prod keeps it off; see config/urls.py).
ADMIN_ENABLED = env.bool("DJANGO_ADMIN_ENABLED", default=False)

# Session-cookie auth for a same-site frontend (SPEC D8).
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"

# The web UI (Phase 5). The install callback redirects here; empty = the callback returns JSON.
FRONTEND_URL = env.str("FRONTEND_URL", default="")
# The UI proxies /api/* to Django, so its Origin must be trusted for CSRF checks.
CSRF_TRUSTED_ORIGINS = env.list(
    "DJANGO_CSRF_TRUSTED_ORIGINS", default=[FRONTEND_URL] if FRONTEND_URL else []
)

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_THROTTLE_CLASSES": ["apps.core.throttling.ScopedRateThrottle"],
    "DEFAULT_THROTTLE_RATES": {
        "auth": env("AUTH_THROTTLE_RATE", default="10/min"),
        "retry": env("RETRY_THROTTLE_RATE", default="20/hour"),
        "webhook": env("WEBHOOK_THROTTLE_RATE", default="600/min"),
        "github": env("GITHUB_THROTTLE_RATE", default="60/min"),
        "sandbox_runner": env("SANDBOX_RUNNER_THROTTLE_RATE", default="120/min"),
        "llm_key": env("LLM_KEY_THROTTLE_RATE", default="10/hour"),
    },
    "DEFAULT_PAGINATION_CLASS": "apps.core.pagination.IdCursorPagination",
    "PAGE_SIZE": 25,
}

SPECTACULAR_SETTINGS = {
    "TITLE": "BuildFix AI API",
    "VERSION": "0.1.0",
    "SERVE_INCLUDE_SCHEMA": False,
    # Stable enum names for the generated frontend types.
    "ENUM_NAME_OVERRIDES": {
        "InvestigationStatusEnum": "apps.investigations.models.InvestigationStatus",
        "ValidationStatusEnum": "apps.investigations.models.ValidationStatus",
        "ExecutionStatusEnum": "apps.investigations.models.ExecutionStatus",
        "PullRequestStatusEnum": "apps.pull_requests.models.PullRequestStatus",
    },
}

# Cache (throttle counters, short-lived data)
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": env("REDIS_URL", default="redis://localhost:6379/0"),
    }
}

# Celery
REDIS_URL = env("REDIS_URL", default="redis://localhost:6379/0")
CELERY_BROKER_URL = REDIS_URL
CELERY_RESULT_BACKEND = REDIS_URL
CELERY_TASK_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_TIME_LIMIT = env.int("CELERY_TASK_TIME_LIMIT", default=30 * 60)

# LLM (SPEC §5.8). OpenAI for the MVP; nodes never read these directly.
BUILDFIX_LLM_PROVIDER = env("BUILDFIX_LLM_PROVIDER", default="openai")
BUILDFIX_LLM_MODEL = env("BUILDFIX_LLM_MODEL", default="gpt-5.4-mini")
OPENAI_API_KEY = env("OPENAI_API_KEY", default="")
# Bring-your-own OpenAI keys (organization or individual) are stored AES-256-GCM encrypted
# with this 32-byte key (URL-safe base64). `make env` generates one; production requires it.
BYOK_ENCRYPTION_KEY = env("BYOK_ENCRYPTION_KEY", default="")

# Agent limits (SPEC §3.4, §3.7)
BUILDFIX_MAX_PATCH_ATTEMPTS = env.int("BUILDFIX_MAX_PATCH_ATTEMPTS", default=3)
BUILDFIX_MIN_CONFIDENCE = env.float("BUILDFIX_MIN_CONFIDENCE", default=0.5)
BUILDFIX_LLM_REASONING_EFFORT = env("BUILDFIX_LLM_REASONING_EFFORT", default="medium")

# Spend and safety gate (apps/investigations/intake.py)
BUILDFIX_INTAKE_PAUSED = env.bool("BUILDFIX_INTAKE_PAUSED", default=False)
BUILDFIX_MAX_RUNS_PER_ORG_PER_DAY = env.int("BUILDFIX_MAX_RUNS_PER_ORG_PER_DAY", default=20)
# audit_1 H3: patches may change .github/workflows/ only when this is on. A pushed workflow
# change runs with the repository's secrets before review; keep it off unless you accept that.
BUILDFIX_ALLOW_WORKFLOW_CHANGES = env.bool("BUILDFIX_ALLOW_WORKFLOW_CHANGES", default=False)
# Automatic restarts of a run that failed from a transient error (0 = off). Each goes through
# the intake gate; unable_to_fix and permanent errors are final (agent_service/retry_policy.py).
BUILDFIX_AUTO_RETRIES = env.int("BUILDFIX_AUTO_RETRIES", default=3)
# Output budget per model call; reasoning tokens count against it (field test 2026-12-22).
BUILDFIX_LLM_MAX_OUTPUT_TOKENS = env.int("BUILDFIX_LLM_MAX_OUTPUT_TOKENS", default=32_000)
# Optional stronger OpenAI model for root cause and patch ("" = BUILDFIX_LLM_MODEL everywhere).
BUILDFIX_LLM_STRONG_MODEL = env("BUILDFIX_LLM_STRONG_MODEL", default="")
# Allow a patch that only edits the failing test (off: such patches are refused, field test S15).
BUILDFIX_ALLOW_TEST_ONLY_FIXES = env.bool("BUILDFIX_ALLOW_TEST_ONLY_FIXES", default=False)
# Every 5 minutes, look for failed runs whose webhook never arrived (item 5).
BUILDFIX_POLL_MISSED_RUNS = env.bool("BUILDFIX_POLL_MISSED_RUNS", default=True)
BUILDFIX_MISSED_RUN_LOOKBACK_MINUTES = env.int("BUILDFIX_MISSED_RUN_LOOKBACK_MINUTES", default=60)
# OpenRouter (user-supplied keys only): its OpenAI-compatible Responses API and the model a key
# uses when none is chosen.
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
OPENROUTER_DEFAULT_MODEL = env("OPENROUTER_DEFAULT_MODEL", default="z-ai/glm-5.3:free")
# NVIDIA (user-supplied keys only): the hosted API speaks Chat Completions (ChatCompletionsClient).
NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"
NVIDIA_DEFAULT_MODEL = env("NVIDIA_DEFAULT_MODEL", default="nvidia/nemotron-3-ultra-550b-a55b")
# Seconds one run on a non-OpenAI provider (OpenRouter, NVIDIA) may spend waiting out 429s; free
# tiers throttle hard. Keep it well under AGENT_TIMEOUT_SECONDS. 0 = never wait.
# OPENROUTER_RATE_LIMIT_WAIT_SECONDS is the older name and still read.
LLM_RATE_LIMIT_WAIT_SECONDS = env.int(
    "LLM_RATE_LIMIT_WAIT_SECONDS",
    default=env.int("OPENROUTER_RATE_LIMIT_WAIT_SECONDS", default=300),
)
BUILDFIX_AUTO_RETRY_DELAY_SECONDS = env.int("BUILDFIX_AUTO_RETRY_DELAY_SECONDS", default=30)
# audit_2 L1: at most one agent task per organization at a time; its other runs wait (re-queued
# every minute) instead of taking the workers other organizations need.
BUILDFIX_ONE_AGENT_RUN_PER_ORG = env.bool("BUILDFIX_ONE_AGENT_RUN_PER_ORG", default=True)

# Agent runtime (PLAN Phase 2)
AGENT_MAX_TOOL_CALLS = env.int("AGENT_MAX_TOOL_CALLS", default=15)
AGENT_MAX_LOG_BYTES = env.int("AGENT_MAX_LOG_BYTES", default=5 * 1024 * 1024)
AGENT_MAX_TARBALL_BYTES = env.int("AGENT_MAX_TARBALL_BYTES", default=100 * 1024 * 1024)
# A workspace archive is the extracted (uncompressed) repository: allow 4x the tarball cap.
SANDBOX_ARCHIVE_MAX_BYTES = env.int(
    "SANDBOX_ARCHIVE_MAX_BYTES", default=4 * AGENT_MAX_TARBALL_BYTES
)
AGENT_TIMEOUT_SECONDS = env.int("AGENT_TIMEOUT_SECONDS", default=600)
AGENT_CHECKPOINTER = env("AGENT_CHECKPOINTER", default="postgres")  # "postgres" or "memory"
AGENT_WORKSPACE_DIR = env("AGENT_WORKSPACE_DIR", default="") or None

# Sandbox (SPEC §3.6, PLAN Phase 3). Only the sandbox worker uses these to talk to Docker.
SANDBOX_IMAGE = env("SANDBOX_IMAGE", default="buildfix-sandbox:py3.12")
SANDBOX_RUNTIME = env("SANDBOX_RUNTIME", default="runc")
SANDBOX_NETWORK = env("SANDBOX_NETWORK", default="buildfix-sandbox")
# The sandbox network must be a Docker `internal` network; its only way out is this proxy
# (sandbox-images/egress-proxy: HTTPS CONNECT to PyPI only). Missing or wrong = run refused.
SANDBOX_PROXY = env("SANDBOX_PROXY", default="sandbox-proxy:3128")
# e.g. "runsc" (gVisor): refuse every run unless this runtime is configured and registered.
SANDBOX_REQUIRED_RUNTIME = env("SANDBOX_REQUIRED_RUNTIME", default="")
# Sandbox host only: the systemd slice that caps all sandbox runs (Phase 6.3 S7).
SANDBOX_CGROUP_PARENT = env("SANDBOX_CGROUP_PARENT", default="")
SANDBOX_CPUS = env.float("SANDBOX_CPUS", default=2.0)
SANDBOX_MEMORY = env("SANDBOX_MEMORY", default="2g")
SANDBOX_PIDS = env.int("SANDBOX_PIDS", default=256)
SANDBOX_WORK_SIZE = env("SANDBOX_WORK_SIZE", default="1g")
SANDBOX_DEPS_SIZE = env("SANDBOX_DEPS_SIZE", default="2g")
SANDBOX_INSTALL_TIMEOUT = env.int("SANDBOX_INSTALL_TIMEOUT", default=240)
SANDBOX_TEST_TIMEOUT = env.int("SANDBOX_TEST_TIMEOUT", default=180)
SHARED_WORKSPACE_DIR = env("SHARED_WORKSPACE_DIR", default="/tmp/buildfix-workspaces")  # noqa: S108
# Phase 6.3 job API: sandbox-runner pulls runs from /api/internal/sandbox/ with a runner key.
SANDBOX_RUNNER_CONCURRENCY = env.int("SANDBOX_RUNNER_CONCURRENCY", default=1)  # leases per key
SANDBOX_LEASE_SECONDS = env.int("SANDBOX_LEASE_SECONDS", default=300)  # renewed by heartbeats
# Workspace archives for sandbox-runner. "local" = SHARED_WORKSPACE_DIR, served by the app
# through signed URLs (dev); "s3" = a versioned bucket, presigned GETs pinned to the object
# version.
SANDBOX_ARCHIVE_STORAGE = env("SANDBOX_ARCHIVE_STORAGE", default="local")
SANDBOX_ARCHIVE_URL_SECONDS = env.int("SANDBOX_ARCHIVE_URL_SECONDS", default=600)
SANDBOX_ARCHIVE_BASE_URL = env("SANDBOX_ARCHIVE_BASE_URL", default="")  # "" = the claim's host
SANDBOX_ARCHIVE_BUCKET = env("SANDBOX_ARCHIVE_BUCKET", default="")
SANDBOX_ARCHIVE_PREFIX = env("SANDBOX_ARCHIVE_PREFIX", default="handoff/")
SANDBOX_ARCHIVE_KMS_KEY_ID = env("SANDBOX_ARCHIVE_KMS_KEY_ID", default="")
SANDBOX_ARCHIVE_REGION = env("SANDBOX_ARCHIVE_REGION", default="")
if SANDBOX_ARCHIVE_STORAGE not in ("local", "s3"):
    raise ImproperlyConfigured("SANDBOX_ARCHIVE_STORAGE must be 'local' or 's3'")
if SANDBOX_ARCHIVE_STORAGE == "s3" and not SANDBOX_ARCHIVE_BUCKET:
    raise ImproperlyConfigured("SANDBOX_ARCHIVE_STORAGE=s3 needs SANDBOX_ARCHIVE_BUCKET")
if not 60 <= SANDBOX_ARCHIVE_URL_SECONDS <= 600:
    raise ImproperlyConfigured("SANDBOX_ARCHIVE_URL_SECONDS must be between 60 and 600")
STUCK_INVESTIGATION_MINUTES = env.int("STUCK_INVESTIGATION_MINUTES", default=30)

# GitHub App (SPEC §3.2). Private key: inline PEM or a file path.
GITHUB_APP_ID = env("GITHUB_APP_ID", default="")
GITHUB_APP_PRIVATE_KEY = env("GITHUB_APP_PRIVATE_KEY", default="")
GITHUB_APP_PRIVATE_KEY_PATH = env("GITHUB_APP_PRIVATE_KEY_PATH", default="")
GITHUB_APP_SLUG = env("GITHUB_APP_SLUG", default="")
GITHUB_WEBHOOK_SECRET = env("GITHUB_WEBHOOK_SECRET", default="")
GITHUB_CLIENT_ID = env("GITHUB_CLIENT_ID", default="")
GITHUB_CLIENT_SECRET = env("GITHUB_CLIENT_SECRET", default="")
GITHUB_INSTALL_STATE_MAX_AGE = env.int("GITHUB_INSTALL_STATE_MAX_AGE", default=3600)
# Private beta: GitHub accounts (logins or numeric ids) BuildFix may act for. Empty = none.
GITHUB_ALLOWED_ACCOUNTS: list[str] = env.list("GITHUB_ALLOWED_ACCOUNTS", default=[])
WEBHOOK_MAX_BYTES = env.int("WEBHOOK_MAX_BYTES", default=5 * 1024 * 1024)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    # Signed archive tokens (?t=) are credentials: redacted from request lines (M1).
    "filters": {"redact_query_tokens": {"()": "apps.core.log_filters.RedactQueryTokens"}},
    "formatters": {
        "plain": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"},
        "django.server": {
            "()": "django.utils.log.ServerFormatter",
            "format": "[{server_time}] {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "plain",
            "filters": ["redact_query_tokens"],
        },
        "django.server": {"class": "logging.StreamHandler", "formatter": "django.server"},
    },
    "loggers": {
        # The dev server's request log (runserver): same output as Django's default, minus tokens.
        "django.server": {
            "handlers": ["django.server"],
            "filters": ["redact_query_tokens"],
            "level": "INFO",
            "propagate": False,
        },
    },
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", default="INFO")},
}
