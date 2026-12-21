"""Authentication for the internal sandbox job API (Phase 6.3).

A sandbox host holds one runner key and sends ``Authorization: Bearer <key_id>.<secret>``.
The app stores only a SHA-256 of the 256-bit secret and compares in constant time. Sessions
and CSRF play no part: the internal views use this class alone, so a logged-in browser can't
call them and the runner key can't call anything else.
"""

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from typing import Any

from django.conf import settings
from django.http import Http404
from django.utils import timezone
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import BasePermission
from rest_framework.request import Request

from .models import SandboxRunnerKey

_SCHEME = b"bearer"


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def create_runner_key(name: str) -> tuple[SandboxRunnerKey, str]:
    """A new runner key. The returned ``<key_id>.<secret>`` is shown once and never stored."""
    key_id = secrets.token_hex(8)
    secret = secrets.token_urlsafe(32)  # 256 bits
    row = SandboxRunnerKey.objects.create(name=name, key_id=key_id, secret_hash=_hash(secret))
    return row, f"{key_id}.{secret}"


@dataclass(frozen=True)
class RunnerPrincipal:
    """``request.user`` for a runner: authenticated, but not a user and never staff."""

    key: SandboxRunnerKey
    is_authenticated: bool = True
    is_staff: bool = False
    is_superuser: bool = False
    is_active: bool = True

    @property
    def pk(self) -> str:  # throttling keys requests by it: one bucket per runner key
        return f"runner-{self.key.pk}"


class RunnerKeyAuthentication(BaseAuthentication):
    def authenticate(self, request: Request) -> tuple[RunnerPrincipal, SandboxRunnerKey] | None:
        parts = get_authorization_header(request).split()
        if not parts or parts[0].lower() != _SCHEME:
            return None  # no credential: the permission check answers 401
        if len(parts) != 2:
            raise AuthenticationFailed("Invalid runner credential.")
        try:
            token = parts[1].decode("ascii")
        except UnicodeDecodeError as exc:
            raise AuthenticationFailed("Invalid runner credential.") from exc
        key_id, _, secret = token.partition(".")
        if not key_id or not secret:
            raise AuthenticationFailed("Invalid runner credential.")
        key = SandboxRunnerKey.objects.filter(key_id=key_id, revoked_at__isnull=True).first()
        # Hash even when the key is unknown, so timing doesn't tell which key IDs exist.
        expected = key.secret_hash if key else _hash(secrets.token_urlsafe(32))
        if not hmac.compare_digest(_hash(secret), expected) or key is None:
            raise AuthenticationFailed("Invalid runner credential.")
        SandboxRunnerKey.objects.filter(pk=key.pk).update(last_used_at=timezone.now())
        return RunnerPrincipal(key), key

    def authenticate_header(self, request: Request) -> str:
        return 'Bearer realm="sandbox-runner"'


class IsRunner(BasePermission):
    def has_permission(self, request: Request, view: Any) -> bool:
        return isinstance(request.auth, SandboxRunnerKey)


def require_runner_dispatch() -> None:
    """The internal API exists only while runs are dispatched to sandbox-runner."""
    if settings.SANDBOX_DISPATCH != "runner":
        raise Http404
