"""Celery tasks for the ``sandbox`` queue. Only the sandbox worker consumes this queue."""

from typing import Any

from celery import shared_task
from django.conf import settings

from .services import Executor, execute_pending_runs, mark_unrun_as_error

# Per run: install + check + the isolated re-run of new failures (capped) + slack.
_LIMIT = (
    settings.SANDBOX_INSTALL_TIMEOUT
    + settings.SANDBOX_TEST_TIMEOUT
    + min(settings.SANDBOX_TEST_TIMEOUT, 300)
    + 120
)


def get_executor() -> Executor:
    from .executor import DockerExecutor

    return DockerExecutor()


def resume_agent(investigation_id: int) -> None:
    from apps.agent_service.tasks import run_investigation

    run_investigation.delay(investigation_id)


@shared_task(name="sandbox.run_validation", acks_late=True, time_limit=2 * _LIMIT + 60)
def run_validation(investigation_id: int, run_number: int, attempt: int) -> dict[str, Any]:
    """Run the queued baseline/patched checks for one attempt, then wake the agent up."""
    try:
        executor = get_executor()
        runs = execute_pending_runs(investigation_id, run_number, attempt, executor)
    except Exception as exc:  # noqa: BLE001 - record it; the agent decides what it means
        mark_unrun_as_error(investigation_id, run_number, attempt, f"{type(exc).__name__}: {exc}")
        runs = []
    resume_agent(investigation_id)
    return {"ran": [r.kind for r in runs]}
