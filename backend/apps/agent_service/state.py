"""Typed LangGraph state (SPEC §4.2). Values are plain JSON-able data so checkpoints serialize."""

from typing import Any, TypedDict


class AgentState(TypedDict, total=False):
    # identity
    investigation_id: int
    repository_id: int
    workflow_run_id: int
    repo_full_name: str
    installation_id: int
    commit_sha: str
    # logs
    logs: str
    parsed_log: dict[str, Any]
    # analysis
    error_analysis: dict[str, Any]
    repository_context: dict[str, Any]
    root_cause: dict[str, Any]
    confidence: float
    # patching
    proposed_patch: str
    patch_ok: bool
    patch_feedback: str
    retry_count: int
    validation_output: str
    validation_status: str
    # validation (Phase 3)
    sandbox_archives: dict[str, str]
    check_command: list[str]
    sandbox_runs: dict[str, int]
    sandbox_installs: dict[str, list[list[str]]]
    sandbox_envs: dict[str, dict[str, str]]  # CI env pass-through per run kind (ci_env.py)
    check_workdir: str  # the failing step's working-directory (ci_env.ci_workdir), "" = root
    # outcome
    validated: bool
    pull_request_url: str
    final_status: str
    retryable: bool  # a `failed` end caused by a transient error (retry_policy.py)
    environment_refused: bool  # a workflow/conftest change was refused in this run
    feedback_history: list[str]  # every earlier attempt's problem and log, oldest first
    reproduction: str  # redacted sandbox output of the failing check before any change
    status_reason: str
    workspace_path: str
