"""Process-wide GitHub client built from settings (one token cache per worker process)."""

from functools import lru_cache
from pathlib import Path

import httpx
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from .client import GitHubAppAuth, GitHubClient


def _private_key() -> str:
    if settings.GITHUB_APP_PRIVATE_KEY:
        return str(settings.GITHUB_APP_PRIVATE_KEY).replace("\\n", "\n")
    if settings.GITHUB_APP_PRIVATE_KEY_PATH:
        return Path(settings.GITHUB_APP_PRIVATE_KEY_PATH).read_text()
    raise ImproperlyConfigured("Set GITHUB_APP_PRIVATE_KEY or GITHUB_APP_PRIVATE_KEY_PATH")


@lru_cache(maxsize=1)
def get_github_client() -> GitHubClient:
    if not settings.GITHUB_APP_ID:
        raise ImproperlyConfigured("Set GITHUB_APP_ID to use the GitHub App")
    http = httpx.Client(timeout=60)
    auth = GitHubAppAuth(str(settings.GITHUB_APP_ID), _private_key(), http)
    return GitHubClient(
        auth,
        http=http,
        max_log_bytes=settings.AGENT_MAX_LOG_BYTES,
        max_tarball_bytes=settings.AGENT_MAX_TARBALL_BYTES,
        oauth_client_id=str(settings.GITHUB_CLIENT_ID),
        oauth_client_secret=str(settings.GITHUB_CLIENT_SECRET),
    )
