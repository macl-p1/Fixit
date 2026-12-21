from django.db.models import Count, OuterRef, QuerySet, Subquery
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, serializers, status
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle

from apps.accounts.request import current_user
from apps.github_integration import services as github_services
from apps.github_integration.client import GitHubError
from apps.github_integration.models import GitHubInstallation
from apps.investigations.models import Investigation
from apps.organizations.scoping import OrgScopedReadOnlyViewSet
from apps.organizations.services import scope_to_user
from apps.pull_requests.models import PullRequest

from .models import Repository
from .serializers import RepositorySerializer


class ConnectSerializer(serializers.Serializer[dict[str, int]]):
    installation = serializers.IntegerField(help_text="GitHubInstallation id (not GitHub's)")
    github_repository_id = serializers.IntegerField()


class RepositoryViewSet(mixins.DestroyModelMixin, OrgScopedReadOnlyViewSet[Repository]):
    base_queryset = Repository.objects.filter(is_active=True)
    org_path = "organization"
    serializer_class = RepositorySerializer

    def get_queryset(self) -> QuerySet[Repository]:
        latest = Investigation.objects.filter(repository=OuterRef("pk")).order_by(
            "-created_at", "-pk"
        )
        return (
            super()
            .get_queryset()
            .annotate(
                investigation_count=Count("investigations", distinct=True),
                latest_status=Subquery(latest.values("status")[:1]),
                # the fix behind the newest PR: tells a partial fix from a full pass
                latest_fix_status=Subquery(
                    PullRequest.objects.filter(investigation__repository=OuterRef("pk"))
                    .order_by("-investigation__created_at", "-investigation_id")
                    .values("proposed_fix__validation_status")[:1]
                ),
            )
        )

    def get_throttles(self) -> list[BaseThrottle]:
        if self.action in ("connect",):
            self.throttle_scope = "github"
        return super().get_throttles()

    @extend_schema(
        request=ConnectSerializer, responses={200: RepositorySerializer, 201: RepositorySerializer}
    )
    @action(detail=False, methods=["post"])
    def connect(self, request: Request) -> Response:
        """Connect a repository the GitHub App can access (owners and admins)."""
        user = current_user(request)
        body = ConnectSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        installation = (
            scope_to_user(GitHubInstallation.objects.all(), user, org_path="organization")
            .filter(pk=body.validated_data["installation"])
            .first()
        )
        if installation is None:
            raise NotFound("Installation not found.")
        try:
            repo, created = github_services.connect_repository(
                user, installation, body.validated_data["github_repository_id"]
            )
        except github_services.InstallError as exc:
            return Response({"detail": str(exc)}, status=exc.status)
        except GitHubError as exc:
            return Response({"detail": f"GitHub error: {exc}"}, status=502)
        return Response(
            RepositorySerializer(repo).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    def destroy(self, request: Request, *args: object, **kwargs: object) -> Response:
        """Disconnect: BuildFix stops investigating this repository. History is kept."""
        user = current_user(request)
        try:
            github_services.disconnect_repository(user, self.get_object())
        except github_services.InstallError as exc:
            return Response({"detail": str(exc)}, status=exc.status)
        return Response(status=status.HTTP_204_NO_CONTENT)
