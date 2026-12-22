"""Shared plumbing for agent nodes: dependencies, status changes, workspace, file excerpts."""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from django.conf import settings

from apps.github_integration.client import CommitInfo, Job, PullInfo, WorkflowRun
from apps.investigations.models import Investigation
from apps.investigations.models import InvestigationStatus as S
from apps.investigations.status import transition

from ..llm.base import LLMClient, LLMResult, TokenUsage
from ..prompts import render
from ..redact import is_secret_file, redact_file
from ..state import AgentState
from ..workspace import Workspace

MAX_FILE_CHARS = 15_000
MAX_CONTEXT_CHARS = 80_000


class GitHubAPI(Protocol):
    """The subset of GitHubClient the agent uses (lets tests pass a fake)."""

    def get_workflow_run(
        self, installation_id: int, full_name: str, run_id: int
    ) -> WorkflowRun: ...
    def list_failed_jobs(self, installation_id: int, full_name: str, run_id: int) -> list[Job]: ...
    def list_recent_failed_runs(
        self, installation_id: int, full_name: str, since: Any
    ) -> list[int]: ...
    def download_job_log(self, installation_id: int, full_name: str, job_id: int) -> str: ...
    def download_tarball(self, installation_id: int, full_name: str, sha: str) -> bytes: ...
    # Phase 4: opening the pull request
    def get_commit(self, installation_id: int, full_name: str, sha: str) -> CommitInfo: ...
    def create_tree(
        self,
        installation_id: int,
        full_name: str,
        *,
        base_tree: str,
        entries: list[dict[str, Any]],
        workflows: bool = False,
    ) -> str: ...
    def create_commit(
        self,
        installation_id: int,
        full_name: str,
        *,
        message: str,
        tree: str,
        parents: list[str],
        workflows: bool = False,
    ) -> str: ...
    def create_ref(
        self,
        installation_id: int,
        full_name: str,
        *,
        branch: str,
        sha: str,
        workflows: bool = False,
    ) -> None: ...
    def get_ref_sha(self, installation_id: int, full_name: str, branch: str) -> str | None: ...
    def create_pull(
        self,
        installation_id: int,
        full_name: str,
        *,
        title: str,
        head: str,
        base: str,
        body: str,
        workflows: bool = False,
    ) -> PullInfo: ...
    def find_open_pull(
        self, installation_id: int, full_name: str, branch: str
    ) -> PullInfo | None: ...


@dataclass
class AgentDeps:
    llm: LLMClient
    github: GitHubAPI
    # None = no sandbox (Phase 2 behaviour: stop when the patch applies). Production always
    # uses RunnerSandbox; tests and `make eval --sandbox` use InlineSandbox.
    sandbox: Any = None
    # Optional stronger model for root cause and patch (per-step models, 2026-12-22).
    strong_llm: LLMClient | None = None

    @property
    def reasoning_llm(self) -> LLMClient:
        return self.strong_llm or self.llm


@dataclass
class NodeContext:
    deps: AgentDeps
    investigation: Investigation
    state: AgentState
    usage: TokenUsage = field(default_factory=TokenUsage)
    summary: str = ""

    def track(self, result: LLMResult[Any]) -> None:
        self.usage = self.usage.add(result.usage)

    def advance(self, target: S, reason: str = "") -> None:
        """Move to ``target`` unless already there (re-running a node after a crash is safe)."""
        self.investigation.refresh_from_db(
            fields=["status", "status_reason", "retry_count", "started_at", "completed_at"]
        )
        if self.investigation.status != target:
            transition(self.investigation, target, reason=reason)

    def workspace(self) -> Workspace:
        """The repo at the failing commit; downloaded again if a resumed run lost it."""
        path = self.state.get("workspace_path")
        if path and Path(path).is_dir() and any(Path(path).iterdir()):
            return Workspace(Path(path))
        base = Path(settings.AGENT_WORKSPACE_DIR) if settings.AGENT_WORKSPACE_DIR else None
        workspace = Workspace.create(base_dir=base, prefix=f"buildfix-{self.investigation.pk}-")
        data = self.deps.github.download_tarball(
            self.state["installation_id"], self.state["repo_full_name"], self.state["commit_sha"]
        )
        workspace.extract_tarball(data, max_bytes=settings.AGENT_MAX_TARBALL_BYTES * 4)
        self.state["workspace_path"] = str(workspace.root)
        return workspace


def system_prompt(name: str) -> str:
    return render(name, rules=render("_rules"))


def as_json(data: Any) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False)


def read_excerpt(workspace: Workspace, path: str, max_chars: int = MAX_FILE_CHARS) -> str | None:
    try:
        target = workspace.resolve(path)
    except Exception:  # noqa: BLE001 - any bad path is simply not available
        return None
    if not target.is_file() or is_secret_file(target.name):
        return None
    try:
        text = redact_file(target.name, target.read_text())  # audit_1 M1, audit_2 M2
    except (UnicodeDecodeError, OSError):
        return None
    if len(text) > max_chars:
        text = text[:max_chars] + "\n… [file truncated]"
    return text


def file_block(path: str, content: str) -> str:
    safe = content.replace("</file>", "<\\/file>")
    return f'<file path="{path}">\n{safe}\n</file>'
