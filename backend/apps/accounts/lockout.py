"""Per-email login lockout: after LOGIN_FAILURE_LIMIT failed logins for one email within
LOGIN_FAILURE_WINDOW seconds, that email can't log in until the window passes, whatever
IP address the attempts come from. Keys hold a hash, never the email itself."""

import hashlib

from django.conf import settings
from django.core.cache import cache


def _key(email: str) -> str:
    digest = hashlib.sha256(email.strip().lower().encode()).hexdigest()
    return f"login-failures:{digest}"


def locked_out(email: str) -> bool:
    return int(cache.get(_key(email), 0)) >= int(settings.LOGIN_FAILURE_LIMIT)


def record_failure(email: str) -> None:
    key, window = _key(email), int(settings.LOGIN_FAILURE_WINDOW)
    cache.add(key, 0, timeout=window)  # starts the window on the first failure
    try:
        cache.incr(key)
    except ValueError:  # expired between add and incr
        cache.set(key, 1, timeout=window)


def clear(email: str) -> None:
    cache.delete(_key(email))
