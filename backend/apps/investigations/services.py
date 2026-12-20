from typing import Any

from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.db.models import Count

from apps.organizations.services import scope_to_user
from apps.pull_requests.models import PullRequest
from apps.repositories.models import Repository

from .models import Investigation
from .models import InvestigationStatus as S

FAILED_STATUSES = (S.FAILED, S.UNABLE_TO_FIX)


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
    if organization_id is not None:
        investigations = investigations.filter(repository__organization_id=organization_id)
        repositories = repositories.filter(organization_id=organization_id)
        pull_requests = pull_requests.filter(
            investigation__repository__organization_id=organization_id
        )

    by_status = {s.value: 0 for s in S}
    for row in investigations.values("status").annotate(n=Count("id")):
        by_status[row["status"]] = row["n"]

    return {
        "connected_repositories": repositories.count(),
        "total_investigations": sum(by_status.values()),
        "successful_fixes": by_status[S.COMPLETED],
        "failed_investigations": sum(by_status[s] for s in FAILED_STATUSES),
        "in_progress": sum(
            n for s, n in by_status.items() if s not in (S.COMPLETED, *FAILED_STATUSES)
        ),
        "pull_requests_created": pull_requests.count(),
        "by_status": by_status,
        "recent_activity": list(
            investigations.select_related("repository", "pull_request").order_by(
                "-created_at", "-id"
            )[:10]
        ),
    }
