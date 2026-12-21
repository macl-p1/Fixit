"""How the agent hands sandbox work over (SPEC §4.1 validation).

Outside tests it's always ``RunnerSandbox``: the queued SandboxRun rows *are* the hand-off.
sandbox-runner claims them through the internal job API, and the agent pauses until the last
result of the attempt wakes it (``sandbox_service.leases``). ``InlineSandbox`` runs the same
checks in-process; it's only for tests and ``make eval``.
"""

from typing import Any, Protocol


class SandboxDispatcher(Protocol):
    def submit(self, investigation_id: int, run_number: int, attempt: int) -> None: ...


class RunnerSandbox:
    def submit(self, investigation_id: int, run_number: int, attempt: int) -> None:
        return None  # nothing to send: sandbox-runner pulls queued runs


class InlineSandbox:
    def __init__(self, executor: Any) -> None:
        self.executor = executor

    def submit(self, investigation_id: int, run_number: int, attempt: int) -> None:
        from apps.sandbox_service.services import execute_pending_runs

        execute_pending_runs(investigation_id, run_number, attempt, self.executor)
