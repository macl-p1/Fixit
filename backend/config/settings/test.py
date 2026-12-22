"""Test settings: no network, fast hashing, eager Celery.

Uses DATABASE_URL when set (CI runs Postgres); otherwise an in-memory SQLite DB
so `uv run pytest` works without Docker.
"""

import os

os.environ.setdefault("DJANGO_SECRET_KEY", "test-only-not-secret")
os.environ.setdefault("DATABASE_URL", "sqlite://:memory:")

from .base import *

DEBUG = False
ALLOWED_HOSTS = ["testserver", "localhost"]
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True
CELERY_BROKER_URL = "memory://"
CELERY_RESULT_BACKEND = "cache+memory://"
OPENAI_API_KEY = ""
BYOK_ENCRYPTION_KEY = "dGVzdC1vbmx5LWJ5b2stZW5jcnlwdGlvbi1rZXktISE="  # 32 bytes, tests only
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
REST_FRAMEWORK = {
    **REST_FRAMEWORK,
    "DEFAULT_THROTTLE_RATES": {
        "auth": "10/min",
        "retry": "100/min",
        "webhook": "1000/min",
        "github": "1000/min",
        "sandbox_runner": "10000/min",
        "llm_key": "10000/min",
    },
}
AGENT_CHECKPOINTER = "memory"
GITHUB_APP_ID = ""
GITHUB_APP_PRIVATE_KEY = ""
GITHUB_APP_SLUG = "buildfix-test"
GITHUB_WEBHOOK_SECRET = "test-webhook-secret"  # noqa: S105 - test-only
GITHUB_CLIENT_ID = ""
GITHUB_CLIENT_SECRET = ""
FRONTEND_URL = ""  # callback returns JSON in tests unless a test overrides it
ADMIN_ENABLED = True
REGISTRATION_MODE = "open"  # tests of invite-only registration override this
BUILDFIX_AUTO_RETRIES = 0  # failure paths stay visible; tests/agent/test_auto_retry.py turns it on
GITHUB_ALLOWED_ACCOUNTS = ["*"]  # tests of the allowlist override this
BUILDFIX_INTAKE_PAUSED = False
BUILDFIX_MAX_RUNS_PER_ORG_PER_DAY = 1000
TRUSTED_PROXY_COUNT = 0
