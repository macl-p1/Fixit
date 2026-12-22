from typing import Any

from django.db import IntegrityError, models, transaction
from drf_spectacular.utils import (
    OpenApiParameter,
    extend_schema,
    extend_schema_view,
    inline_serializer,
)
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import BaseSerializer
from rest_framework.throttling import BaseThrottle
from rest_framework.views import APIView

from apps.core.throttling import ScopedRateThrottle
from apps.organizations.scoping import OrgScopedReadOnlyViewSet, int_param
from apps.organizations.services import is_org_admin

from .intake import IntakeRefused, check_intake
from .models import Investigation, InvestigationStatus, WaitingRun
from .serializers import (
    InvestigationDetailSerializer,
    InvestigationListSerializer,
    InvestigationLogsSerializer,
)
from .services import dashboard_summary, with_fix_status
from .status import InvalidTransition, StaleStatus, reset_for_retry


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter("repository", int),
            OpenApiParameter("status", str, enum=InvestigationStatus.values),
            OpenApiParameter("organization", int),
        ]
    )
)
class InvestigationViewSet(OrgScopedReadOnlyViewSet[Investigation]):
    base_queryset = Investigation.objects.select_related(
        "repository", "pull_request", "llm_key_user"
    )
    org_path = "repository__organization"

    def get_serializer_class(self) -> type[BaseSerializer[Any]]:
        if self.action == "list":
            return InvestigationListSerializer
        if self.action == "logs":
            return InvestigationLogsSerializer
        return InvestigationDetailSerializer

    def get_queryset(self) -> models.QuerySet[Investigation]:
        qs = with_fix_status(super().get_queryset())
        if self.action in ("retrieve", "retry"):
            return qs.prefetch_related("status_changes", "fixes", "sandbox_runs")
        if self.action == "logs":
            return qs.prefetch_related("executions", "sandbox_runs")
        if self.action != "list":
            return qs
        repo_id = int_param(self.request, "repository")
        if repo_id is not None:
            qs = qs.filter(repository_id=repo_id)
        status_filter = self.request.query_params.get("status")
        if status_filter:
            if status_filter not in InvestigationStatus.values:
                raise ValidationError({"status": "Unknown status."})
            qs = qs.filter(status=status_filter)
        return qs

    def get_throttles(self) -> list[BaseThrottle]:
        if self.action == "retry":
            self.throttle_scope = "retry"
            return [ScopedRateThrottle()]
        return super().get_throttles()

    @extend_schema(
        request=None,
        responses={202: InvestigationDetailSerializer, 403: dict, 409: dict, 429: dict, 503: dict},
    )
    @action(detail=True, methods=["post"])
    def retry(self, request: Request, pk: str | None = None) -> Response:
        """Start the investigation over (only from failed / unable_to_fix)."""
        investigation = self.get_object()
        # audit_1 L1: a retry is a paid run, so it needs the role that connects repositories.
        if not is_org_admin(request.user, investigation.repository.organization_id):
            return Response(
                {"detail": "Only owners and admins can retry investigations.", "code": "forbidden"},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            with transaction.atomic():
                # Same gate as a new investigation: pause, allowlist, one active run per
                # repository and the daily cap, with the organization row locked.
                check_intake(investigation.repository, retrying=investigation.pk)
                reset_for_retry(investigation, reason=f"Manual retry by {request.user}")
                # This run is started by a person: their individual OpenAI key (if any) pays.
                Investigation.objects.filter(pk=investigation.pk).update(
                    started_by_id=request.user.pk, auto_retries=0
                )
        except IntakeRefused as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status)
        except IntegrityError:  # another investigation became active in the meantime
            return Response(
                {"detail": "BuildFix is already working on another failure in this repository."},
                status=status.HTTP_409_CONFLICT,
            )
        except (InvalidTransition, StaleStatus) as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        from apps.agent_service.tasks import run_investigation

        pk_value = investigation.pk
        transaction.on_commit(lambda: run_investigation.delay(pk_value))
        investigation = self.get_queryset().get(pk=pk_value)
        return Response(
            InvestigationDetailSerializer(investigation).data, status=status.HTTP_202_ACCEPTED
        )

    @action(detail=True, methods=["get"])
    def logs(self, request: Request, pk: str | None = None) -> Response:
        """Failure logs and the agent's per-node execution records."""
        return Response(InvestigationLogsSerializer(self.get_object()).data)


class WaitingRunSerializer(serializers.ModelSerializer[WaitingRun]):
    """A run refused by the daily limit that starts on its own once there's room."""

    repository = serializers.CharField(source="repository.full_name", read_only=True)

    class Meta:
        model = WaitingRun
        fields = (
            "id",
            "repository",
            "workflow_run_id",
            "workflow_name",
            "branch",
            "commit_sha",
            "reason",
            "created_at",
        )
        read_only_fields = fields


DashboardSerializer = inline_serializer(
    "Dashboard",
    {
        "connected_repositories": serializers.IntegerField(),
        "total_investigations": serializers.IntegerField(),
        "successful_fixes": serializers.IntegerField(),
        "fixes_with_preexisting_failures": serializers.IntegerField(),
        "failed_investigations": serializers.IntegerField(),
        "in_progress": serializers.IntegerField(),
        "pull_requests_created": serializers.IntegerField(),
        "by_status": serializers.DictField(child=serializers.IntegerField()),
        "recent_activity": InvestigationListSerializer(many=True),
        "waiting_runs": WaitingRunSerializer(many=True),
    },
)


class DashboardView(APIView):
    @extend_schema(
        parameters=[OpenApiParameter("organization", int)], responses={200: DashboardSerializer}
    )
    def get(self, request: Request) -> Response:
        summary = dashboard_summary(request.user, int_param(request, "organization"))
        summary["recent_activity"] = InvestigationListSerializer(
            summary["recent_activity"], many=True
        ).data
        summary["waiting_runs"] = WaitingRunSerializer(summary["waiting_runs"], many=True).data
        return Response(summary)
