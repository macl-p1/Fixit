import pytest
from rest_framework.test import APIClient


@pytest.mark.django_db
def test_health_ok() -> None:
    response = APIClient().get("/api/v1/health/")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}


def test_celery_queues_route_by_task_prefix() -> None:
    from config.celery import app

    router = app.amqp.router
    assert router.route({}, "agent.ping")["queue"].name == "agent"
    assert router.route({}, "sandbox.ping")["queue"].name == "sandbox"


def test_ping_tasks_run_eagerly() -> None:
    from apps.core.tasks import agent_ping, sandbox_ping

    assert agent_ping.delay().get() == "pong"
    assert sandbox_ping.delay().get() == "pong"
