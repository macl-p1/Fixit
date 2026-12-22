"""Celery application.

One queue, ``agent`` (SPEC §3.1): LangGraph investigations, GitHub API, LLM calls, and the
bookkeeping for sandbox runs. Sandbox jobs themselves don't use Celery: sandbox-runner pulls
them from the internal job API (Phase 6.3).
"""

import os

from celery import Celery
from kombu import Queue

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.dev")

app = Celery("buildfix")
app.config_from_object("django.conf:settings", namespace="CELERY")

app.conf.task_queues = (Queue("agent"),)
app.conf.task_default_queue = "agent"
app.conf.task_routes = {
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
    "poll-missed-failures": {
        "task": "agent.poll_missed_failures",
        "schedule": 300.0,  # every 5 minutes (BUILDFIX_POLL_MISSED_RUNS turns it off)
    },
    "start-waiting-runs": {
        "task": "agent.start_waiting_runs",
        "schedule": 300.0,  # every 5 minutes: runs that waited for the daily limit
    },
    "release-expired-sandbox-leases": {
        "task": "agent.release_expired_sandbox_leases",
        "schedule": 60.0,
    },
}

app.autodiscover_tasks()
