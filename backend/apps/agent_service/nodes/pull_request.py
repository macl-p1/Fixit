from typing import Any

from apps.agent_service.state import AgentState
from apps.investigations.models import ACCEPTED_VALIDATION, ProposedFix
from apps.investigations.models import InvestigationStatus as S
from apps.pull_requests.models import PullRequest
from apps.sandbox_service.models import RunKind, SandboxRun

from ..pull_requests import build_body, open_pull_request, tree_entries
from .base import NodeContext


def create_pull_request(state: AgentState, ctx: NodeContext) -> dict[str, Any]:
    ctx.advance(S.CREATING_PR)
    inv = ctx.investigation
    pr = PullRequest.objects.filter(investigation=inv).first()
    if pr is None:
        fix = (
            ProposedFix.objects.filter(
                investigation=inv,
                run_number=inv.run_number,
                validation_status__in=ACCEPTED_VALIDATION,
            )
            .order_by("-attempt_number")
            .first()
        )
        if fix is None:
            return {
                "final_status": S.FAILED,
                "status_reason": "No validated fix to open a pull request for.",
            }
        runs = SandboxRun.objects.filter(investigation=inv, run_number=inv.run_number)
        baseline = runs.filter(kind=RunKind.BASELINE).order_by("attempt_number").first()
        patched = runs.filter(kind=RunKind.PATCHED, attempt_number=fix.attempt_number).first()
        body = build_body(inv, fix, baseline=baseline, patched=patched)
        entries = tree_entries(ctx.workspace().root, fix.patch)
        pr = open_pull_request(inv, fix, ctx.deps.github, entries=entries, body=body)
    ctx.summary = f"PR #{pr.number} on {pr.branch_name} → {pr.base_branch}"
    return {
        "final_status": S.COMPLETED,
        "status_reason": f"Pull request opened: {pr.url}",
        "pull_request_url": pr.url,
    }
