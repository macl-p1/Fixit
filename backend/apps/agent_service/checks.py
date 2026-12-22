"""Startup checks for agent settings (audit_2 L4)."""

from typing import Any

from django.conf import settings
from django.core.checks import Error, register


@register()
def check_stuck_threshold(app_configs: Any, **kwargs: Any) -> list[Error]:
    """The reaper fails a run with no progress for STUCK_INVESTIGATION_MINUTES and may retry it
    at once. Celery kills an agent task AGENT_TIMEOUT_SECONDS + 60 s after it starts, so the
    threshold must be longer than that, or a slow but live worker could overlap its retry."""
    hard_limit = int(settings.AGENT_TIMEOUT_SECONDS) + 60
    stuck = int(settings.STUCK_INVESTIGATION_MINUTES) * 60
    if stuck <= hard_limit + 60:
        return [
            Error(
                f"STUCK_INVESTIGATION_MINUTES ({settings.STUCK_INVESTIGATION_MINUTES}) must be "
                f"longer than the agent's hard time limit ({hard_limit} s) plus a minute",
                hint="Raise STUCK_INVESTIGATION_MINUTES or lower AGENT_TIMEOUT_SECONDS.",
                id="buildfix.E001",
            )
        ]
    return []
