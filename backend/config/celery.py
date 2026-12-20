"""Celery application.

Two queues (SPEC §3.1):
- ``agent``: LangGraph investigations, GitHub API, LLM calls.
- ``sandbox``: the only workers allowed to talk to the Docker daemon.
"""

import os

from celery import Celery
from kombu import Queue

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.dev")

app = Celery("buildfix")
app.config_from_object("django.conf:settings", namespace="CELERY")

app.conf.task_queues = (Queue("agent"), Queue("sandbox"))
app.conf.task_default_queue = "agent"
app.conf.task_routes = {
    "sandbox.*": {"queue": "sandbox"},
    "agent.*": {"queue": "agent"},
}
# Reliability defaults (SPEC §12): a task is acked only after it finishes,
# and is re-queued if the worker dies mid-task. Tasks must be idempotent.
app.conf.task_acks_late = True
app.conf.task_reject_on_worker_lost = True
app.conf.worker_prefetch_multiplier = 1

# Periodic jobs (run by the `beat` service).
app.conf.beat_schedule = {
    "reap-stuck-investigations": {
        "task": "agent.reap_stuck_investigations",
        "schedule": 300.0,  # every 5 minutes
    },
}

app.autodiscover_tasks()
