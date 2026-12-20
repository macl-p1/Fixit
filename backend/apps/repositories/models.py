from django.db import models

from apps.github_integration.models import GitHubInstallation
from apps.organizations.models import Organization


class Repository(models.Model):
    """A connected GitHub repository (SPEC §5.1)."""

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="repositories"
    )
    installation = models.ForeignKey(
        GitHubInstallation, on_delete=models.CASCADE, related_name="repositories"
    )
    github_repository_id = models.BigIntegerField(unique=True)
    name = models.CharField(max_length=100)
    full_name = models.CharField(max_length=200)
    default_branch = models.CharField(max_length=255, default="main")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("full_name",)
        verbose_name_plural = "repositories"

    def __str__(self) -> str:
        return self.full_name
