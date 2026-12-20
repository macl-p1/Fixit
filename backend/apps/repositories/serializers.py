from rest_framework import serializers

from .models import Repository


class RepositorySerializer(serializers.ModelSerializer[Repository]):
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
        )


class RepositoryRefSerializer(serializers.ModelSerializer[Repository]):
    class Meta:
        model = Repository
        fields = ("id", "full_name")
