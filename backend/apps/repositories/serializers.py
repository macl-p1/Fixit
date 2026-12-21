from rest_framework import serializers

from .models import Repository


class RepositorySerializer(serializers.ModelSerializer[Repository]):
    # Annotated by RepositoryViewSet.get_queryset (with_investigation_summary).
    investigation_count = serializers.IntegerField(read_only=True, default=0)
    latest_status = serializers.CharField(read_only=True, allow_null=True, default=None)
    latest_fix_status = serializers.CharField(read_only=True, allow_null=True, default=None)

    class Meta:
        model = Repository
        fields = (
            "id",
            "organization",
            "github_repository_id",
            "name",
            "full_name",
            "default_branch",
            "is_active",
            "created_at",
            "investigation_count",
            "latest_status",
            "latest_fix_status",
        )


class RepositoryRefSerializer(serializers.ModelSerializer[Repository]):
    class Meta:
        model = Repository
        fields = ("id", "full_name")
