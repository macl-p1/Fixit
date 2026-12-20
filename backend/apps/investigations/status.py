"""The only way to change Investigation.status (SPEC §7, CLAUDE.md conventions).

Each transition is validated, compare-and-set (two workers can't both move the same
investigation), and recorded as a StatusChange row.
"""

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import Investigation, StatusChange
from .models import InvestigationStatus as S

FINAL_STATUSES: frozenset[S] = frozenset({S.COMPLETED, S.FAILED, S.UNABLE_TO_FIX})

_TRANSITIONS: dict[S, frozenset[S]] = {
    S.PENDING: frozenset({S.FETCHING_LOGS}),
    # unable_to_fix here: the run didn't actually fail, or it has no failed jobs.
    S.FETCHING_LOGS: frozenset({S.ANALYZING, S.UNABLE_TO_FIX}),
    S.ANALYZING: frozenset({S.GENERATING_PATCH, S.UNABLE_TO_FIX}),
    S.GENERATING_PATCH: frozenset({S.VALIDATING, S.RETRYING, S.UNABLE_TO_FIX}),
    S.VALIDATING: frozenset({S.CREATING_PR, S.RETRYING, S.UNABLE_TO_FIX}),
    S.RETRYING: frozenset({S.GENERATING_PATCH, S.UNABLE_TO_FIX}),
    S.CREATING_PR: frozenset({S.COMPLETED}),
}
# Any non-final status may fail on an unhandled error.
_TRANSITIONS = {src: dsts | {S.FAILED} for src, dsts in _TRANSITIONS.items()}


class InvalidTransition(Exception):
    pass


class StaleStatus(Exception):
    """The investigation's status changed in the database since it was loaded."""


class RetryLimitReached(InvalidTransition):
    pass


def max_patch_attempts() -> int:
    return int(settings.BUILDFIX_MAX_PATCH_ATTEMPTS)


def can_transition(src: str, dst: str) -> bool:
    return S(dst) in _TRANSITIONS.get(S(src), frozenset())


@transaction.atomic
def transition(investigation: Investigation, new_status: S, *, reason: str = "") -> None:
    src = S(investigation.status)
    if not can_transition(src, new_status):
        raise InvalidTransition(f"{src} -> {new_status} is not allowed")

    fields: dict[str, object] = {"status": new_status, "status_reason": reason[:500]}
    now = timezone.now()
    if src == S.PENDING:
        fields["started_at"] = now
    if new_status in FINAL_STATUSES:
        fields["completed_at"] = now
    if new_status == S.RETRYING:
        attempts_so_far = investigation.retry_count + 1
        if attempts_so_far >= max_patch_attempts():
            raise RetryLimitReached(
                f"{attempts_so_far} patch attempts used; the limit is {max_patch_attempts()}"
            )
        fields["retry_count"] = investigation.retry_count + 1

    updated = Investigation.objects.filter(
        pk=investigation.pk, status=src, retry_count=investigation.retry_count
    ).update(**fields)
    if updated != 1:
        raise StaleStatus(f"investigation {investigation.pk} is no longer {src}")

    StatusChange.objects.create(
        investigation=investigation, from_status=src, to_status=new_status, reason=reason[:500]
    )
    for name, value in fields.items():
        setattr(investigation, name, value)
