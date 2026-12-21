from typing import Any

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.pull_requests.serializers import PullRequestRefSerializer
from apps.repositories.serializers import RepositoryRefSerializer
from apps.sandbox_service.serializers import SandboxRunSerializer

from .models import AgentExecution, Investigation, ProposedFix, StatusChange


class InvestigationListSerializer(serializers.ModelSerializer[Investigation]):
    repository = RepositoryRefSerializer(read_only=True)
    pull_request = PullRequestRefSerializer(read_only=True, allow_null=True)
    fix_status = serializers.SerializerMethodField()

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_fix_status(self, obj: Investigation) -> Any:
        """Validation status of the PR's fix, or else of the latest attempt in this run."""
        if hasattr(obj, "fix_status"):
            return obj.fix_status
        from .services import with_fix_status

        annotated = with_fix_status(Investigation.objects.filter(pk=obj.pk)).first()
        return getattr(annotated, "fix_status", None)

    class Meta:
        model = Investigation
        fields: tuple[str, ...] = (
            "id",
            "repository",
            "workflow_name",
            "branch",
            "commit_sha",
            "status",
            "status_reason",
            "error_type",
            "confidence",
            "retry_count",
            "created_at",
            "completed_at",
            "pull_request",
            "fix_status",
        )


class StatusChangeSerializer(serializers.ModelSerializer[StatusChange]):
    class Meta:
        model = StatusChange
        fields = ("from_status", "to_status", "reason", "created_at")


class ProposedFixSerializer(serializers.ModelSerializer[ProposedFix]):
    class Meta:
        model = ProposedFix
        fields = (
            "id",
            "run_number",
            "attempt_number",
            "patch",
            "explanation",
            "files_changed",
            "validation_status",
            "validation_output",
            "validation_report",
            "exit_code",
            "created_at",
        )


class LLMKeyUsedSerializer(serializers.Serializer[Any]):
    kind = serializers.ChoiceField(choices=["", "platform", "organization", "personal"])
    name = serializers.CharField()
    user = serializers.CharField()


class InvestigationDetailSerializer(InvestigationListSerializer):
    run_url = serializers.SerializerMethodField()
    status_history = StatusChangeSerializer(source="status_changes", many=True, read_only=True)
    fixes = ProposedFixSerializer(many=True, read_only=True)
    sandbox_runs = SandboxRunSerializer(many=True, read_only=True)
    llm_key = serializers.SerializerMethodField()

    class Meta(InvestigationListSerializer.Meta):
        fields = (
            *InvestigationListSerializer.Meta.fields,
            "workflow_run_id",
            "run_attempt",
            "run_number",
            "run_url",
            "root_cause",
            "affected_files",
            "explanation",
            "started_at",
            "status_history",
            "fixes",
            "sandbox_runs",
            "llm_key",
        )
        read_only_fields = ("run_number",)

    @extend_schema_field(LLMKeyUsedSerializer)
    def get_llm_key(self, obj: Investigation) -> dict[str, str]:
        """Which OpenAI key paid for the current run (never the key itself)."""
        user = obj.llm_key_user
        return {
            "kind": obj.llm_key_source,
            "name": obj.get_llm_key_source_display() if obj.llm_key_source else "",
            "user": user.email if user is not None else "",
        }

    def get_run_url(self, obj: Investigation) -> str:
        return (
            f"https://github.com/{obj.repository.full_name}/actions/runs/"
            f"{obj.workflow_run_id}/attempts/{obj.run_attempt}"
        )


class AgentExecutionSerializer(serializers.ModelSerializer[AgentExecution]):
    class Meta:
        model = AgentExecution
        fields = (
            "id",
            "node_name",
            "attempt_number",
            "status",
            "input_summary",
            "output_summary",
            "error",
            "token_usage",
            "started_at",
            "finished_at",
            "duration_ms",
        )


class InvestigationLogsSerializer(serializers.ModelSerializer[Investigation]):
    executions = AgentExecutionSerializer(many=True, read_only=True)
    sandbox_runs = SandboxRunSerializer(many=True, read_only=True)

    class Meta:
        model = Investigation
        fields = ("id", "failure_logs", "executions", "sandbox_runs")
