"""Invite-only registration (private beta). See REGISTRATION_MODE in settings."""

import hashlib
import secrets
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from .models import Invitation, User

MODES = ("open", "invite", "closed")


class RegistrationRefused(Exception):
    """Registration isn't possible. The message never says whether an invite exists."""

    def __init__(self, message: str, status: int = 403) -> None:
        super().__init__(message)
        self.status = status


def registration_mode() -> str:
    mode = str(settings.REGISTRATION_MODE).strip().lower()
    return mode if mode in MODES else "closed"  # unknown value: fail closed


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_invitation(
    email: str, *, created_by: User | None = None, days: int = 7
) -> tuple[Invitation, str]:
    """Returns the invitation and its token (shown once; only the hash is kept)."""
    token = secrets.token_urlsafe(32)
    invitation = Invitation.objects.create(
        email=email.strip().lower(),
        token_hash=_hash(token),
        created_by=created_by,
        expires_at=timezone.now() + timedelta(days=days),
    )
    return invitation, token


def claim_invitation(token: str, email: str) -> Invitation:
    """Lock and check an invitation for this email. Call inside the registration transaction;
    ``mark_used`` afterwards. Raises RegistrationRefused (one message for every failure)."""
    refused = RegistrationRefused("This invitation is invalid, used or expired.")
    if not token or len(token) > 200:
        raise refused
    invitation = Invitation.objects.select_for_update().filter(token_hash=_hash(token)).first()
    if (
        invitation is None
        or invitation.used_at is not None
        or invitation.expires_at <= timezone.now()
        or not secrets.compare_digest(invitation.email, email.strip().lower())
    ):
        raise refused
    return invitation


def mark_used(invitation: Invitation, user: User) -> None:
    updated = Invitation.objects.filter(pk=invitation.pk, used_at__isnull=True).update(
        used_at=timezone.now(), used_by=user
    )
    if updated != 1:  # select_for_update makes this unreachable on PostgreSQL
        raise RegistrationRefused("This invitation is invalid, used or expired.")
