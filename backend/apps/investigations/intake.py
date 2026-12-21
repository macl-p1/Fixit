"""Who may start (or retry) an investigation right now: the spend and safety gate.

Every path that creates or restarts an investigation calls ``check_intake`` inside its
transaction (webhook-started runs, the investigate_run command, manual retry):

- the global pause switch (BUILDFIX_INTAKE_PAUSED or the IntakeSwitch row);
- the GitHub account allowlist (private beta);
- one investigation in progress per repository (also a partial unique constraint);
- a rolling 24-hour cap on runs per organization (new investigations + retries).

The organization row is locked first, so two concurrent starts or retries for the same
organization are counted one after the other and can't both slip under the cap.
"""

from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from apps.github_integration.allowlist import installation_allowed
from apps.organizations.models import Organization
from apps.repositories.models import Repository

from .models import IntakeSwitch, Investigation, StatusChange
from .models import InvestigationStatus as S

FINAL = (S.COMPLETED, S.FAILED, S.UNABLE_TO_FIX)
WINDOW = timedelta(hours=24)


class IntakeRefused(Exception):
    def __init__(self, message: str, status: int, code: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def intake_paused() -> tuple[bool, str]:
    if settings.BUILDFIX_INTAKE_PAUSED:
        return True, "paused by configuration (BUILDFIX_INTAKE_PAUSED)"
    row = IntakeSwitch.objects.filter(pk=1).values_list("paused", "reason").first()
    return (bool(row[0]), str(row[1])) if row else (False, "")


def set_paused(paused: bool, reason: str = "") -> None:
    IntakeSwitch.objects.update_or_create(pk=1, defaults={"paused": paused, "reason": reason[:200]})


def runs_in_window(organization_id: int) -> int:
    """New investigations plus manual retries in the last 24 hours (each one is a run)."""
    since = timezone.now() - WINDOW
    created = Investigation.objects.filter(
        repository__organization_id=organization_id, created_at__gte=since
    ).count()
    retried = StatusChange.objects.filter(
        investigation__repository__organization_id=organization_id,
        to_status=S.PENDING,
        created_at__gte=since,
    ).count()
    return created + retried


def check_intake(repository: Repository, *, retrying: int | None = None) -> None:
    """Raise IntakeRefused unless a run may start now. Call inside ``transaction.atomic()``;
    ``retrying`` is the id of the investigation being retried (it isn't "another" run)."""
    paused, reason = intake_paused()
    if paused:
        raise IntakeRefused(
            f"BuildFix is paused: {reason}" if reason else "BuildFix is paused.", 503, "paused"
        )
    if not installation_allowed(repository.installation):
        raise IntakeRefused(
            "This repository's GitHub account isn't on the private-beta allowlist.",
            403,
            "account_not_allowed",
        )
    Organization.objects.select_for_update().filter(pk=repository.organization_id).first()
    active = Investigation.objects.filter(repository=repository).exclude(status__in=FINAL)
    if retrying is not None:
        active = active.exclude(pk=retrying)
    if active.exists():
        raise IntakeRefused(
            "BuildFix is already working on another failure in this repository.",
            409,
            "repository_busy",
        )
    limit = int(settings.BUILDFIX_MAX_RUNS_PER_ORG_PER_DAY)
    if limit > 0 and runs_in_window(repository.organization_id) >= limit:
        raise IntakeRefused(
            f"Daily limit reached: {limit} investigation runs per organization in 24 hours.",
            429,
            "daily_limit",
        )
