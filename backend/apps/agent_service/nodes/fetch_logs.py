from typing import Any

from apps.agent_service.state import AgentState
from apps.github_integration.client import GitHubNotFound
from apps.investigations.models import InvestigationStatus as S

from ..log_parser import parse_job_log
from ..redact import redact
from .base import NodeContext

MAX_JOBS = 3
MAX_COMBINED_CHARS = 40_000


def fetch_failure_logs(state: AgentState, ctx: NodeContext) -> dict[str, Any]:
    ctx.advance(S.FETCHING_LOGS)
    gh, inst, repo, run_id = (
        ctx.deps.github,
        state["installation_id"],
        state["repo_full_name"],
        state["workflow_run_id"],
    )
    run = gh.get_workflow_run(inst, repo, run_id)
    if run.conclusion not in ("failure", "timed_out"):
        ctx.summary = f"run conclusion {run.conclusion}"
        return {
            "final_status": S.UNABLE_TO_FIX,
            "status_reason": f"The workflow run did not fail (conclusion: {run.conclusion}).",
        }
    jobs = gh.list_failed_jobs(inst, repo, run_id)[:MAX_JOBS]
    if not jobs:
        ctx.summary = "no failed jobs"
        return {"final_status": S.UNABLE_TO_FIX, "status_reason": "The run has no failed jobs."}

    per_job = MAX_COMBINED_CHARS // len(jobs)
    sections: list[str] = []
    merged: dict[str, list[str]] = {
        "error_lines": [],
        "file_paths": [],
        "failing_tests": [],
        "collection_errors": [],
    }
    failed_step = command = None
    for job in jobs:
        try:
            raw = gh.download_job_log(inst, repo, job.id)
        except GitHubNotFound as exc:
            raise GitHubNotFound(
                f"Could not download job logs (they may have expired): {exc}", exc.status
            ) from exc
        parsed = parse_job_log(redact(raw), max_excerpt_chars=per_job)
        failed_step = failed_step or parsed.failed_step
        command = command or parsed.command
        for key in merged:
            for value in getattr(parsed, key):
                if value not in merged[key]:
                    merged[key].append(value)
        sections.append(
            f"### Job: {job.name}\nFailed step: {parsed.failed_step or 'unknown'}\n{parsed.excerpt}"
        )

    logs = redact("\n\n".join(sections))
    inv = ctx.investigation
    inv.failure_logs = logs
    inv.workflow_name = run.name or inv.workflow_name
    inv.branch = run.head_branch or inv.branch
    inv.commit_sha = run.head_sha
    inv.run_attempt = run.run_attempt
    inv.save(update_fields=["failure_logs", "workflow_name", "branch", "commit_sha", "run_attempt"])

    ctx.summary = f"{len(jobs)} failed job(s); step {failed_step!r}; {len(logs)} chars kept"
    return {
        "logs": logs,
        "commit_sha": run.head_sha,
        "parsed_log": {"failed_step": failed_step, "command": command, **merged},
    }
