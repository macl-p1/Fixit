from .base import *

DEBUG = False

SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = True
SECURE_HSTS_SECONDS = 60 * 60 * 24 * 365
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_CONTENT_TYPE_NOSNIFF = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True

# --- Fail closed: production refuses to start with unsafe settings ---------------------------
from django.core.exceptions import ImproperlyConfigured  # noqa: E402

ADMIN_ENABLED = env.bool("DJANGO_ADMIN_ENABLED", default=False)
# The sandbox must run under gVisor in production (the dedicated sandbox host, PLAN 6.3).
SANDBOX_REQUIRED_RUNTIME = env("SANDBOX_REQUIRED_RUNTIME", default="runsc")


def _check_production_settings() -> None:
    problems = []
    if len(SECRET_KEY) < 50 or SECRET_KEY.startswith(("change-me", "test-only")):
        problems.append("DJANGO_SECRET_KEY must be a long random value")
    if not ALLOWED_HOSTS or "*" in ALLOWED_HOSTS:
        problems.append("DJANGO_ALLOWED_HOSTS must list the real host names")
    if REGISTRATION_MODE not in ("invite", "closed"):
        problems.append("REGISTRATION_MODE must be invite or closed during the private beta")
    if "*" in [a.strip() for a in GITHUB_ALLOWED_ACCOUNTS]:
        problems.append("GITHUB_ALLOWED_ACCOUNTS may not be '*' in production")
    if SANDBOX_REQUIRED_RUNTIME != "runsc":
        problems.append("SANDBOX_REQUIRED_RUNTIME must be runsc (gVisor) in production")
    # M1: workspace archives reach the sandbox host only through S3 (version-pinned presigned
    # URLs, SSE-KMS), never through the app's own signed URLs.
    if SANDBOX_ARCHIVE_STORAGE != "s3":
        problems.append("SANDBOX_ARCHIVE_STORAGE must be s3 in production")
    if not SANDBOX_ARCHIVE_BUCKET:
        problems.append("SANDBOX_ARCHIVE_BUCKET is required in production")
    if not SANDBOX_ARCHIVE_KMS_KEY_ID:
        problems.append("SANDBOX_ARCHIVE_KMS_KEY_ID is required in production (SSE-KMS)")
    try:  # BYOK: user-supplied OpenAI keys are only ever stored encrypted with this key
        from apps.llm_keys.crypto import encryption_key

        encryption_key()
    except ImproperlyConfigured:
        problems.append("BYOK_ENCRYPTION_KEY must be 32 random bytes (URL-safe base64)")
    if TRUSTED_PROXY_COUNT and not TRUSTED_PROXY_NETWORKS:
        problems.append("TRUSTED_PROXY_COUNT needs TRUSTED_PROXY_NETWORKS")
    if problems:
        raise ImproperlyConfigured("unsafe production settings: " + "; ".join(problems))


_check_production_settings()
