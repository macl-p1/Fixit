"""How the agent hands sandbox work over (SPEC §4.1 validation).

In production it's always ``CelerySandbox``: the job goes to the ``sandbox`` queue, which
only the sandbox worker consumes, and the agent pauses until that worker wakes it up.
``InlineSandbox`` runs the same code in-process; it's only for tests and ``make eval``.
"""

from typing import Any, Protocol

from django.db import transaction


class SandboxDispatcher(Protocol):
    def submit(self, investigation_id: int, run_number: int, attempt: int) -> None: ...


class CelerySandbox:
    def submit(self, investigation_id: int, run_number: int, attempt: int) -> None:
        from apps.sandbox_service.tasks import run_validation

        transaction.on_commit(lambda: run_validation.delay(investigation_id, run_number, attempt))


class InlineSandbox:
    def __init__(self, executor: Any) -> None:
        self.executor = executor

    def submit(self, investigation_id: int, run_number: int, attempt: int) -> None:
        from apps.sandbox_service.services import execute_pending_runs

        execute_pending_runs(investigation_id, run_number, attempt, self.executor)
