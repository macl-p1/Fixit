"""Handing sandbox runs to sandbox hosts through the internal job API (Phase 6.3, SPEC §3.6).

A runner claims one queued run at a time and gets a lease: a random token of which only a
hash is stored. It keeps the lease alive with heartbeats and (S2) posts the result with it.
Ordering is today's: oldest first, and a patched run is never handed out while its attempt's
baseline is queued or running. ``known_failures`` is computed here, on the app side, exactly
as the Celery worker computes it. A lease that runs out puts the run back in the queue once;
the second time the run ends as ``error: sandbox host lost``, which the agent never counts as
a pass.
"""

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from .executor import SandboxResult
from .handoff import ArchiveUnavailable, get_storage
from .models import RunKind, RunStatus, SandboxRun, SandboxRunnerKey
from .services import _save, baseline_failures, delete_archive, run_time_limit
from .tasks import resume_agent

MAX_CLAIMS = 2  # the first claim plus one re-queue after a lost host
HOST_LOST = "sandbox host lost"
_ARCHIVE_ATTEMPTS = 10  # runs with a missing archive skipped per claim before giving up


class LeaseConflict(Exception):
    """Not this runner's run, not running, or the wrong lease."""


class LeaseExpired(Exception):
    """The lease (or the run's deadline) has passed."""


def run_deadline_seconds() -> int:
    """The longest a run may hold a lease in total, heartbeats included."""
    return run_time_limit()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _lease_fields_cleared(run: SandboxRun) -> None:
    run.leased_by = None
    run.lease_hash = ""
    run.lease_expires_at = None


def _requeue_released(run: SandboxRun) -> None:
    """Back to the queue, on purpose (the holder is stopping, or its key was revoked): the
    claim it used is given back, unlike a lost host's. The archive stays for the next runner."""
    _lease_fields_cleared(run)
    run.status = RunStatus.QUEUED
    run.started_at = None
    run.image = ""
    run.claim_count = max(run.claim_count - 1, 0)
    run.save(
        update_fields=[
            "status",
            "started_at",
            "image",
            "claim_count",
            "leased_by",
            "lease_hash",
            "lease_expires_at",
        ]
    )


def release(key: SandboxRunnerKey, run_id: int, lease: str, now: datetime | None = None) -> None:
    """M2: the key holding this lease hands the run back (it is stopping). Only the holder, with
    that exact, unexpired lease; the lease is dead afterwards."""
    now = now or timezone.now()
    with transaction.atomic():
        _requeue_released(_held_lease(key, run_id, lease, now))


def revoke_key(key_id: str, now: datetime | None = None) -> int:
    """L2: revoke a runner key and hand back every lease it holds, at once. Returns how many.
    Raises SandboxRunnerKey.DoesNotExist if there's no active key with that ID. Locks the key
    row as claims do, so a claim can't slip in between."""
    now = now or timezone.now()
    with transaction.atomic():
        key = (
            SandboxRunnerKey.objects.select_for_update()
            .filter(key_id=key_id, revoked_at__isnull=True)
            .first()
        )
        if key is None:
            raise SandboxRunnerKey.DoesNotExist
        key.revoked_at = now
        key.save(update_fields=["revoked_at"])
        held = (
            SandboxRun.objects.select_for_update()
            .filter(leased_by=key, status=RunStatus.RUNNING)
            .exclude(lease_hash="")
        )
        released = 0
        for run in held:
            _requeue_released(run)
            released += 1
    return released


def release_expired_leases(now: datetime | None = None) -> int:
    """Re-queue (once) or fail the API-leased runs whose lease has run out."""
    now = now or timezone.now()
    released = 0
    with transaction.atomic():
        expired = (
            SandboxRun.objects.select_for_update(skip_locked=True)
            .filter(status=RunStatus.RUNNING, lease_expires_at__lt=now)
            .exclude(lease_hash="")
        )
        for run in expired:
            _lease_fields_cleared(run)
            if run.claim_count < MAX_CLAIMS:
                run.status = RunStatus.QUEUED
                run.started_at = None
                run.image = ""
            else:
                run.status = RunStatus.ERROR
                run.error = HOST_LOST
                run.finished_at = now
                transaction.on_commit(partial(delete_archive, run.archive))
            run.save(
                update_fields=[
                    "status",
                    "started_at",
                    "image",
                    "error",
                    "finished_at",
                    "leased_by",
                    "lease_hash",
                    "lease_expires_at",
                ]
            )
            if run.status == RunStatus.ERROR:
                _resume_when_attempt_done(run)
            released += 1
    return released


def _resume_when_attempt_done(run: SandboxRun) -> None:
    """Wake the agent once the attempt's runs are all done (as the Celery task does after its
    batch). Earlier would only make it wait again."""
    pending = SandboxRun.objects.filter(
        investigation_id=run.investigation_id,
        run_number=run.run_number,
        attempt_number=run.attempt_number,
        status__in=(RunStatus.QUEUED, RunStatus.RUNNING),
    ).exists()
    if not pending:
        transaction.on_commit(partial(resume_agent, run.investigation_id))


def _claimable(key: SandboxRunnerKey) -> Any:
    baseline_pending = SandboxRun.objects.filter(
        investigation=OuterRef("investigation"),
        run_number=OuterRef("run_number"),
        attempt_number=OuterRef("attempt_number"),
        kind=RunKind.BASELINE,
        status__in=(RunStatus.QUEUED, RunStatus.RUNNING),
    )
    return (
        SandboxRun.objects.select_for_update(skip_locked=True)
        .filter(status=RunStatus.QUEUED)
        .filter(**_tenant_filter(key))
        .exclude(Q(kind=RunKind.PATCHED) & Exists(baseline_pending))
        .order_by("created_at", "pk")
    )


def _tenant_filter(key: SandboxRunnerKey) -> dict[str, Any]:
    """A key bound to an organization sees only that organization's runs (audit_1 H4)."""
    if key.organization_id is None:
        return {}
    return {"investigation__repository__organization_id": key.organization_id}


def claim_next(
    key: SandboxRunnerKey, now: datetime | None = None, *, base_url: str = ""
) -> dict[str, Any] | None:
    """Lease the next run to ``key``, or None if there's nothing for it to do. The claim
    carries a short-lived URL for that run's archive (only), with its SHA-256 and size."""
    release_expired_leases(now)
    now = now or timezone.now()
    with transaction.atomic():
        # One claim at a time per key, so two parallel claims can't both pass the limit.
        SandboxRunnerKey.objects.select_for_update().get(pk=key.pk)
        active = (
            SandboxRun.objects.filter(leased_by=key, status=RunStatus.RUNNING)
            .exclude(lease_hash="")
            .count()
        )
        if active >= settings.SANDBOX_RUNNER_CONCURRENCY:
            return None
        for _ in range(_ARCHIVE_ATTEMPTS):
            run = _claimable(key).first()
            if run is None:
                return None
            storage = get_storage()
            try:
                info = storage.describe(run.archive)
            except (ArchiveUnavailable, OSError, ValueError) as exc:
                _save(
                    run, SandboxResult(phase="setup", error=f"workspace archive unavailable: {exc}")
                )
                _resume_when_attempt_done(run)
                continue
            lease = secrets.token_urlsafe(32)
            run.status = RunStatus.RUNNING
            run.started_at = now
            run.image = settings.SANDBOX_IMAGE
            run.leased_by = key
            run.lease_hash = _hash(lease)
            run.lease_expires_at = now + timedelta(seconds=settings.SANDBOX_LEASE_SECONDS)
            run.claim_count += 1
            run.archive_sha256 = info.sha256
            run.archive_size = info.size
            run.save(
                update_fields=[
                    "status",
                    "started_at",
                    "image",
                    "leased_by",
                    "lease_hash",
                    "lease_expires_at",
                    "claim_count",
                    "archive_sha256",
                    "archive_size",
                ]
            )
            inv_id, run_number = run.investigation_id, run.run_number
            return {
                "run_id": run.pk,
                "lease": lease,
                "lease_expires_at": run.lease_expires_at,
                "label": (f"inv-{inv_id}-run-{run_number}-attempt-{run.attempt_number}-{run.kind}"),
                "check": list(run.check_command),
                "install": [list(c) for c in run.install_commands],
                "known_failures": (
                    baseline_failures(inv_id, run_number) if run.kind == RunKind.PATCHED else None
                ),
                "env": dict(run.ci_env or {}),
                "workdir": run.check_workdir,
                # Minted only now, for this run's archive and this lease. Never logged.
                "archive_url": storage.download_url(run.archive, info, run=run, base_url=base_url),
                "archive_sha256": info.sha256,
                "archive_size_bytes": info.size,
            }
    return None


def heartbeat(
    key: SandboxRunnerKey, run_id: int, lease: str, now: datetime | None = None
) -> datetime:
    """Extend a lease. Never past the run's overall deadline."""
    now = now or timezone.now()
    with transaction.atomic():
        run = _held_lease(key, run_id, lease, now)
        deadline = (run.started_at or now) + timedelta(seconds=run_deadline_seconds())
        if deadline <= now:
            raise LeaseExpired
        renewed = now + timedelta(seconds=settings.SANDBOX_LEASE_SECONDS)
        run.lease_expires_at = min(renewed, deadline)
        run.save(update_fields=["lease_expires_at"])
        return run.lease_expires_at


def _held_lease(key: SandboxRunnerKey, run_id: int, lease: str, now: datetime) -> SandboxRun:
    """The run, locked, if ``key`` holds it with this lease and the lease is still valid."""
    run = (
        SandboxRun.objects.select_for_update()
        .filter(pk=run_id, leased_by=key, status=RunStatus.RUNNING)
        .exclude(lease_hash="")
        .first()
    )
    if run is None or not hmac.compare_digest(_hash(lease), run.lease_hash):
        raise LeaseConflict
    if run.lease_expires_at is None or run.lease_expires_at <= now:
        raise LeaseExpired
    return run


def accept_result(
    key: SandboxRunnerKey,
    run_id: int,
    lease: str,
    result: SandboxResult,
    now: datetime | None = None,
) -> SandboxRun:
    """Save a (validated, redacted) result for a leased run, once. The lease is used up, the
    archive deleted, and the agent woken when the attempt is done."""
    now = now or timezone.now()
    with transaction.atomic():
        run = _held_lease(key, run_id, lease, now)
        _save(run, result)  # same fields and rules as the Celery worker
        run.lease_hash = ""
        run.lease_expires_at = None
        run.save(update_fields=["lease_hash", "lease_expires_at"])
        delete_archive(run.archive)  # as the Celery worker does: the result no longer needs it
        _resume_when_attempt_done(run)
    return run
