from celery import shared_task


@shared_task(name="agent.ping")
def agent_ping() -> str:
    """Smoke-test task for the agent queue."""
    return "pong"


@shared_task(name="sandbox.ping")
def sandbox_ping() -> str:
    """Smoke-test task for the sandbox queue."""
    return "pong"
