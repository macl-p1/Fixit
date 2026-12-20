"""Celery entry point for the agent (``agent`` queue)."""

from datetime import timedelta
from typing import Any

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.core.cache import cache
from django.db.models import Max
from django.utils import timezone

from . import services

_SOFT_LIMIT = settings.AGENT_TIMEOUT_SECONDS
_HARD_LIMIT = settings.AGENT_TIMEOUT_SECONDS + 60


def lock_key(investigation_id: int) -> str:
    return f"agent:investigation:{investigation_id}:lock"


@shared_task(
    name="agent.run_investigation",
    acks_late=True,
    soft_time_limit=_SOFT_LIMIT,
    time_limit=_HARD_LIMIT,
)
def run_investigation(investigation_id: int) -> dict[str, Any]:
    """Idempotent: finished investigations are skipped; interrupted ones resume from the
    LangGraph checkpoint; a concurrent duplicate delivery is dropped by the lock."""
    key = lock_key(investigation_id)
    if not cache.add(key, "running", timeout=_HARD_LIMIT + 60):
        return {"skipped": True, "reason": "already running"}
    try:
        return services.execute_investigation(investigation_id)
    except SoftTimeLimitExceeded:
        services.mark_failed(investigation_id, f"Agent timed out after {_SOFT_LIMIT} seconds.")
        return {"status": "failed"}
    finally:
        cache.delete(key)


@shared_task(name="agent.reap_stuck_investigations")
def reap_stuck_investigations() -> int:
    """Fail investigations with no progress for STUCK_INVESTIGATION_MINUTES (SPEC §7).

    Progress = a status change or sandbox activity. A validated fix waiting for Phase 4 is
    not stuck. Returns how many investigations were failed.
    """
    from apps.investigations.models import Investigation
    from apps.investigations.models import InvestigationStatus as S
    from apps.investigations.status import FINAL_STATUSES, StaleStatus, transition
    from apps.sandbox_service.models import RunStatus, SandboxRun

    from .runner import is_validated

    minutes = int(settings.STUCK_INVESTIGATION_MINUTES)
    cutoff = timezone.now() - timedelta(minutes=minutes)
    reaped = 0
    candidates = Investigation.objects.exclude(status__in=FINAL_STATUSES).annotate(
        last_change=Max("status_changes__created_at"),
        last_sandbox_created=Max("sandbox_runs__created_at"),
        last_sandbox_started=Max("sandbox_runs__started_at"),
        last_sandbox_finished=Max("sandbox_runs__finished_at"),
    )
    for inv in candidates:
        moments = [
            inv.created_at,
            inv.last_change,
            inv.last_sandbox_created,
            inv.last_sandbox_started,
            inv.last_sandbox_finished,
        ]
        if max(m for m in moments if m is not None) >= cutoff:
            continue
        if inv.status == S.VALIDATING and is_validated(inv):
            continue
        SandboxRun.objects.filter(
            investigation=inv, status__in=[RunStatus.QUEUED, RunStatus.RUNNING]
        ).update(status=RunStatus.ERROR, error="abandoned: no progress", finished_at=timezone.now())
        try:
            transition(inv, S.FAILED, reason=f"Timed out: no progress for {minutes} minutes.")
            reaped += 1
        except StaleStatus:
            continue  # it moved on while we looked
    return reaped
