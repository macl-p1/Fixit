"""Celery side of sandbox runs (Phase 6.3). Jobs no longer go through a queue: sandbox-runner
pulls queued SandboxRun rows from the internal job API. What's left here runs on the
``agent`` queue: waking the agent when an attempt's runs are done, and releasing leases of
runners that stopped heartbeating."""

from celery import shared_task


def resume_agent(investigation_id: int) -> None:
    from apps.agent_service.tasks import run_investigation

    run_investigation.delay(investigation_id)


@shared_task(name="agent.release_expired_sandbox_leases", acks_late=True)
def release_expired_sandbox_leases() -> int:
    """Re-queue (once) or fail runs whose runner stopped heartbeating, even when no runner is
    claiming (claims also do this). Scheduled every minute by beat."""
    from . import leases

    return leases.release_expired_leases()
