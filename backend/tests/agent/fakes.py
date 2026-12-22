"""In-memory GitHub double with the same interface as GitHubClient (which has its own
respx tests). Counts calls so tests can assert what was (not) fetched."""

import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from apps.github_integration.client import (
    CommitInfo,
    GitHubError,
    GitHubNotFound,
    InstallationInfo,
    Job,
    PullInfo,
    RefExists,
    RepositoryInfo,
    WorkflowRun,
)


def make_run(**overrides: object) -> WorkflowRun:
    values: dict[str, object] = {
        "id": 9,
        "name": "CI",
        "head_branch": "main",
        "head_sha": "a" * 40,
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "failure",
        "event": "push",
        "actor_login": "dev",
        "is_from_fork": False,
    }
    values.update(overrides)
    return WorkflowRun(**values)  # type: ignore[arg-type]


@dataclass
class FakeGitHub:
    run: WorkflowRun = field(default_factory=make_run)
    jobs: list[Job] = field(default_factory=lambda: [Job(2, "test", "failure")])
    logs: dict[int, str] = field(default_factory=dict)
    tarball: bytes = b""
    installation: InstallationInfo = field(
        default_factory=lambda: InstallationInfo(77, "acme", "Organization")
    )
    repository: RepositoryInfo = field(
        default_factory=lambda: RepositoryInfo(1, "shop", "acme/shop", "main")
    )
    calls: Counter[str] = field(default_factory=Counter)
    # Phase 4 writes
    trees: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    commits: dict[str, CommitInfo] = field(default_factory=dict)
    refs: dict[str, str] = field(default_factory=dict)
    pulls: dict[str, PullInfo] = field(default_factory=dict)
    pull_bodies: dict[str, dict[str, str]] = field(default_factory=dict)
    write_error: GitHubError | None = None
    workflow_writes: set[str] = field(default_factory=set)
    # Item 5: polling for missed failures
    recent_failed_runs: list[int] = field(default_factory=list)
    failed_runs_since: list[Any] = field(default_factory=list)
    list_error: GitHubError | None = None

    def get_repo_installation(self, full_name: str) -> InstallationInfo:
        self.calls["get_repo_installation"] += 1
        return self.installation

    def get_repository(self, installation_id: int, full_name: str) -> RepositoryInfo:
        self.calls["get_repository"] += 1
        return self.repository

    def get_workflow_run(self, installation_id: int, full_name: str, run_id: int) -> WorkflowRun:
        self.calls["get_workflow_run"] += 1
        return self.run

    def list_recent_failed_runs(
        self, installation_id: int, full_name: str, since: Any
    ) -> list[int]:
        self.failed_runs_since.append(since)
        if self.list_error is not None:
            raise self.list_error
        return list(self.recent_failed_runs)

    def list_failed_jobs(self, installation_id: int, full_name: str, run_id: int) -> list[Job]:
        self.calls["list_failed_jobs"] += 1
        return self.jobs

    def download_job_log(self, installation_id: int, full_name: str, job_id: int) -> str:
        self.calls["download_job_log"] += 1
        if job_id not in self.logs:
            raise GitHubNotFound("GitHub API error 410 while downloading: logs expired", 410)
        return self.logs[job_id]

    def download_tarball(self, installation_id: int, full_name: str, sha: str) -> bytes:
        self.calls["download_tarball"] += 1
        return self.tarball

    # -- Phase 4: Git Data and pull requests --------------------------------------------------

    def _write(self, name: str, workflows: bool = False) -> None:
        self.calls[name] += 1
        if workflows:
            self.workflow_writes.add(name)
        if self.write_error is not None:
            raise self.write_error

    def get_commit(self, installation_id: int, full_name: str, sha: str) -> CommitInfo:
        self.calls["get_commit"] += 1
        return self.commits.get(sha) or CommitInfo(sha, "basetree", [])

    def create_tree(
        self,
        installation_id: int,
        full_name: str,
        *,
        base_tree: str,
        entries: list[dict[str, Any]],
        workflows: bool = False,
    ) -> str:
        self._write("create_tree", workflows)
        sha = hashlib.sha1(  # noqa: S324 - content address, like git
            json.dumps([base_tree, entries], sort_keys=True).encode()
        ).hexdigest()
        self.trees[sha] = entries
        return sha

    def create_commit(
        self,
        installation_id: int,
        full_name: str,
        *,
        message: str,
        tree: str,
        parents: list[str],
        workflows: bool = False,
    ) -> str:
        self._write("create_commit", workflows)
        sha = f"{len(self.commits) + 1:040x}"
        self.commits[sha] = CommitInfo(sha, tree, list(parents))
        return sha

    def create_ref(
        self,
        installation_id: int,
        full_name: str,
        *,
        branch: str,
        sha: str,
        workflows: bool = False,
    ) -> None:
        self._write("create_ref", workflows)
        if branch in self.refs:
            raise RefExists("GitHub API error 422: Reference already exists", 422)
        self.refs[branch] = sha

    def get_ref_sha(self, installation_id: int, full_name: str, branch: str) -> str | None:
        self.calls["get_ref_sha"] += 1
        return self.refs.get(branch)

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
    ) -> PullInfo:
        self._write("create_pull", workflows)
        number = len(self.pulls) + 1
        pr = PullInfo(number, f"https://github.com/{full_name}/pull/{number}")
        self.pulls[head] = pr
        self.pull_bodies[head] = {"title": title, "base": base, "body": body}
        return pr

    def find_open_pull(self, installation_id: int, full_name: str, branch: str) -> PullInfo | None:
        self.calls["find_open_pull"] += 1
        return self.pulls.get(branch)
