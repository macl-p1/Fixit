"""Login lockout (audit_1 L3). Two limits, both counted over LOGIN_FAILURE_WINDOW seconds:

- per email and client IP: LOGIN_FAILURE_LIMIT failures lock that email from that IP only, so
  one attacker can't lock a user out of their account;
- per email from any IP: LOGIN_FAILURE_GLOBAL_LIMIT (higher) failures lock the email
  everywhere, so a password-spraying botnet still stops.

Keys hold hashes, never the email or IP itself.
"""

import hashlib

from django.conf import settings
from django.core.cache import cache


def _key(email: str, ip: str = "") -> str:
    material = email.strip().lower() + ("|" + ip if ip else "")
    digest = hashlib.sha256(material.encode()).hexdigest()
    return f"login-failures:{'ip' if ip else 'all'}:{digest}"


def _count(key: str) -> int:
    return int(cache.get(key, 0))


def locked_out(email: str, ip: str) -> bool:
    return _count(_key(email, ip)) >= int(settings.LOGIN_FAILURE_LIMIT) or _count(
        _key(email)
    ) >= int(settings.LOGIN_FAILURE_GLOBAL_LIMIT)


def _bump(key: str, window: int) -> None:
    cache.add(key, 0, timeout=window)  # starts the window on the first failure
    try:
        cache.incr(key)
    except ValueError:  # expired between add and incr
        cache.set(key, 1, timeout=window)


def record_failure(email: str, ip: str) -> None:
    window = int(settings.LOGIN_FAILURE_WINDOW)
    _bump(_key(email, ip), window)
    _bump(_key(email), window)


def clear(email: str, ip: str) -> None:
    cache.delete_many([_key(email, ip), _key(email)])
