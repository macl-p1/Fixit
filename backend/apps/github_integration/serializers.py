from rest_framework import serializers

from .models import GitHubInstallation


class GitHubInstallationSerializer(serializers.ModelSerializer[GitHubInstallation]):
    class Meta:
        model = GitHubInstallation
        fields = (
            "id",
            "organization",
            "installation_id",
            "account_login",
            "account_type",
            "suspended_at",
            "created_at",
        )


class AvailableRepositorySerializer(serializers.Serializer[dict[str, object]]):
    github_repository_id = serializers.IntegerField()
    name = serializers.CharField()
    full_name = serializers.CharField()
    default_branch = serializers.CharField()
    connected = serializers.BooleanField()
