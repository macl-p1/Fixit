from rest_framework import serializers

from apps.repositories.serializers import RepositoryRefSerializer

from .models import PullRequest


class PullRequestRefSerializer(serializers.ModelSerializer[PullRequest]):
    class Meta:
        model = PullRequest
        fields = ("id", "number", "url", "status")


class PullRequestSerializer(serializers.ModelSerializer[PullRequest]):
    repository = RepositoryRefSerializer(source="investigation.repository", read_only=True)

    class Meta:
        model = PullRequest
        fields = (
            "id",
            "investigation",
            "repository",
            "number",
            "url",
            "branch_name",
            "base_branch",
            "status",
            "created_at",
        )
        read_only_fields = fields
