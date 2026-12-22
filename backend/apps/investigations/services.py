from typing import Any

from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.db.models import Count, OuterRef, QuerySet, Subquery
from django.db.models.functions import Coalesce

from apps.organizations.services import scope_to_user
from apps.pull_requests.models import PullRequest
from apps.repositories.models import Repository

from .models import Investigation, ProposedFix, ValidationStatus, WaitingRun
from .models import InvestigationStatus as S

FAILED_STATUSES = (S.FAILED, S.UNABLE_TO_FIX)


def with_fix_status(qs: QuerySet[Investigation]) -> QuerySet[Investigation]:
    """Annotate ``fix_status``: the validation status of the fix behind the PR, or else of the
    latest attempt in the current run. Lists use it to tell partial fixes from full passes."""
    pr_fix = PullRequest.objects.filter(investigation=OuterRef("pk")).values(
        "proposed_fix__validation_status"
    )[:1]
    latest = (
        ProposedFix.objects.filter(investigation=OuterRef("pk"), run_number=OuterRef("run_number"))
        .order_by("-attempt_number")
        .values("validation_status")[:1]
    )
    return qs.annotate(fix_status=Coalesce(Subquery(pr_fix), Subquery(latest)))


def dashboard_summary(
    user: AbstractBaseUser | AnonymousUser, organization_id: int | None = None
) -> dict[str, Any]:
    """Numbers for the dashboard page (SPEC §3.8), scoped to the user's organizations."""
    investigations = scope_to_user(
        Investigation.objects.all(), user, org_path="repository__organization"
    )
    repositories = scope_to_user(
        Repository.objects.filter(is_active=True), user, org_path="organization"
    )
    pull_requests = scope_to_user(
        PullRequest.objects.all(), user, org_path="investigation__repository__organization"
    )
    waiting = scope_to_user(
        WaitingRun.objects.select_related("repository"), user, org_path="repository__organization"
    )
    if organization_id is not None:
        waiting = waiting.filter(repository__organization_id=organization_id)
        investigations = investigations.filter(repository__organization_id=organization_id)
        repositories = repositories.filter(organization_id=organization_id)
        pull_requests = pull_requests.filter(
            investigation__repository__organization_id=organization_id
        )

    by_status = {s.value: 0 for s in S}
    for row in investigations.values("status").annotate(n=Count("id")):
        by_status[row["status"]] = row["n"]

    # A PR whose fix left pre-existing failures is not a full success (SPEC §3.6).
    partial = investigations.filter(
        status=S.COMPLETED,
        pull_request__proposed_fix__validation_status=(
            ValidationStatus.PASSED_WITH_PREEXISTING_FAILURES
        ),
    ).count()

    return {
        "waiting_runs": list(waiting.order_by("created_at")[:50]),
        "connected_repositories": repositories.count(),
        "total_investigations": sum(by_status.values()),
        "successful_fixes": by_status[S.COMPLETED] - partial,
        "fixes_with_preexisting_failures": partial,
        "failed_investigations": sum(by_status[s] for s in FAILED_STATUSES),
        "in_progress": sum(
            n for s, n in by_status.items() if s not in (S.COMPLETED, *FAILED_STATUSES)
        ),
        "pull_requests_created": pull_requests.count(),
        "by_status": by_status,
        "recent_activity": list(
            with_fix_status(investigations.select_related("repository", "pull_request")).order_by(
                "-created_at", "-id"
            )[:10]
        ),
    }
