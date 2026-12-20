"""In-memory GitHub double with the same interface as GitHubClient (which has its own
respx tests). Counts calls so tests can assert what was (not) fetched."""

from collections import Counter
from dataclasses import dataclass, field

from apps.github_integration.client import (
    GitHubNotFound,
    InstallationInfo,
    Job,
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

    def get_repo_installation(self, full_name: str) -> InstallationInfo:
        self.calls["get_repo_installation"] += 1
        return self.installation

    def get_repository(self, installation_id: int, full_name: str) -> RepositoryInfo:
        self.calls["get_repository"] += 1
        return self.repository

    def get_workflow_run(self, installation_id: int, full_name: str, run_id: int) -> WorkflowRun:
        self.calls["get_workflow_run"] += 1
        return self.run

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
