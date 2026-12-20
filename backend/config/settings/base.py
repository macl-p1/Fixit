"""Settings shared by every environment. Values come from env vars (see .env.example)."""

from pathlib import Path

import django_stubs_ext
import environ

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

# Session-cookie auth for a same-site frontend (SPEC D8).
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_THROTTLE_CLASSES": ["rest_framework.throttling.ScopedRateThrottle"],
    "DEFAULT_THROTTLE_RATES": {"auth": env("AUTH_THROTTLE_RATE", default="10/min")},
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

# Agent limits (SPEC §3.4, §3.7)
BUILDFIX_MAX_PATCH_ATTEMPTS = env.int("BUILDFIX_MAX_PATCH_ATTEMPTS", default=3)
BUILDFIX_MIN_CONFIDENCE = env.float("BUILDFIX_MIN_CONFIDENCE", default=0.5)
BUILDFIX_LLM_REASONING_EFFORT = env("BUILDFIX_LLM_REASONING_EFFORT", default="medium")

# Agent runtime (PLAN Phase 2)
AGENT_MAX_TOOL_CALLS = env.int("AGENT_MAX_TOOL_CALLS", default=15)
AGENT_MAX_LOG_BYTES = env.int("AGENT_MAX_LOG_BYTES", default=5 * 1024 * 1024)
AGENT_MAX_TARBALL_BYTES = env.int("AGENT_MAX_TARBALL_BYTES", default=100 * 1024 * 1024)
AGENT_TIMEOUT_SECONDS = env.int("AGENT_TIMEOUT_SECONDS", default=600)
AGENT_CHECKPOINTER = env("AGENT_CHECKPOINTER", default="postgres")  # "postgres" or "memory"
AGENT_WORKSPACE_DIR = env("AGENT_WORKSPACE_DIR", default="") or None

# GitHub App (SPEC §3.2). Private key: inline PEM or a file path.
GITHUB_APP_ID = env("GITHUB_APP_ID", default="")
GITHUB_APP_PRIVATE_KEY = env("GITHUB_APP_PRIVATE_KEY", default="")
GITHUB_APP_PRIVATE_KEY_PATH = env("GITHUB_APP_PRIVATE_KEY_PATH", default="")

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"plain": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "plain"}},
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", default="INFO")},
}
