"""Celery entry point for the agent (``agent`` queue)."""

from typing import Any

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.core.cache import cache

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
