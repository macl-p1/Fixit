"""Celery entry point for the agent (``agent`` queue)."""

from datetime import timedelta
from typing import Any

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.core.cache import cache
from django.db.models import Max
from django.utils import timezone

from apps.github_integration.client import GitHubError
from apps.github_integration.factory import get_github_client
from apps.repositories.models import Repository

from . import services

_SOFT_LIMIT = settings.AGENT_TIMEOUT_SECONDS
_HARD_LIMIT = settings.AGENT_TIMEOUT_SECONDS + 60


def lock_key(investigation_id: int) -> str:
    return f"agent:investigation:{investigation_id}:lock"


def org_lock_key(organization_id: int) -> str:
    return f"agent:organization:{organization_id}:lock"


ORG_BUSY_RETRY_SECONDS = 60


def _take_org_slot(investigation_id: int) -> tuple[str | None, bool]:
    """audit_2 L1: at most one agent task per organization at a time, so one organization's
    slow or rate-limited runs can't hold every agent worker. Returns (key, acquired)."""
    from apps.investigations.models import Investigation

    if not settings.BUILDFIX_ONE_AGENT_RUN_PER_ORG:
        return None, True
    org_id = (
        Investigation.objects.filter(pk=investigation_id)
        .values_list("repository__organization_id", flat=True)
        .first()
    )
    if org_id is None:
        return None, True
    key = org_lock_key(org_id)
    me = str(investigation_id)
    if cache.add(key, me, timeout=_HARD_LIMIT + 60) or cache.get(key) == me:
        return key, True
    return key, False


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
    org_key, got_slot = _take_org_slot(investigation_id)
    if not got_slot:
        cache.delete(key)
        run_investigation.apply_async((investigation_id,), countdown=ORG_BUSY_RETRY_SECONDS)
        return {"skipped": True, "reason": "organization busy"}
    try:
        return services.execute_investigation(investigation_id)
    except SoftTimeLimitExceeded:
        services.mark_failed(investigation_id, f"Agent timed out after {_SOFT_LIMIT} seconds.")
        return {"status": "failed"}
    finally:
        cache.delete(key)
        if org_key is not None and cache.get(org_key) == str(investigation_id):
            cache.delete(org_key)


@shared_task(
    name="agent.start_from_webhook",
    acks_late=True,
    autoretry_for=(GitHubError,),
    retry_backoff=30,
    max_retries=3,
)
def start_from_webhook(repository_id: int, run_id: int) -> dict[str, Any]:
    """Queued by the webhook: fetch the run, re-check the guards, create the investigation."""
    repository = (
        Repository.objects.select_related("installation")
        .filter(pk=repository_id, is_active=True, installation__suspended_at__isnull=True)
        .first()
    )
    if repository is None:
        return {"outcome": "repository not connected"}
    try:
        investigation = services.start_for_repository(
            repository, run_id=run_id, github=get_github_client()
        )
    except services.InvestigationRejected as exc:
        if services.wait_for_capacity(repository, exc):
            return {"outcome": f"waiting: {exc}"}
        return {"outcome": f"rejected: {exc}"}
    return {"outcome": "started", "investigation": investigation.pk}


@shared_task(name="agent.start_waiting_runs")
def start_waiting_runs_task() -> int:
    """Start runs that waited for the daily limit once there's room (every 5 minutes)."""
    from apps.github_integration.factory import get_github_client as github_client

    return services.start_waiting_runs(github_client())


@shared_task(name="agent.reap_stuck_investigations")
def reap_stuck_investigations() -> int:
    """Fail investigations with no progress for STUCK_INVESTIGATION_MINUTES (SPEC §7).

    Progress = a status change or sandbox activity. Returns how many investigations were failed.
    """
    from apps.investigations.models import Investigation
    from apps.investigations.models import InvestigationStatus as S
    from apps.investigations.status import FINAL_STATUSES, StaleStatus, transition
    from apps.sandbox_service.models import RunStatus, SandboxRun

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
        SandboxRun.objects.filter(
            investigation=inv, status__in=[RunStatus.QUEUED, RunStatus.RUNNING]
        ).update(status=RunStatus.ERROR, error="abandoned: no progress", finished_at=timezone.now())
        try:
            reason = f"Timed out: no progress for {minutes} minutes."
            transition(inv, S.FAILED, reason=reason)
            reaped += 1
        except StaleStatus:
            continue  # it moved on while we looked
        from .services import schedule_auto_retry

        try:
            schedule_auto_retry(inv.pk, reason)
        except StaleStatus:
            continue  # it moved on while we looked
    return reaped


@shared_task(name="agent.poll_missed_failures")
def poll_missed_failures_task() -> int:
    """Item 5: pick up failed runs whose webhook never arrived (every 5 minutes)."""
    if not settings.BUILDFIX_POLL_MISSED_RUNS:
        return 0
    from apps.github_integration.factory import get_github_client

    from .services import poll_missed_failures

    return poll_missed_failures(get_github_client())
