from django.db import models

from apps.organizations.models import Organization


class GitHubInstallation(models.Model):
    """A GitHub App installation linked to an organization (SPEC §3.2).

    The install flow, App client and webhooks arrive in Phase 4.
    """

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="installations"
    )
    installation_id = models.BigIntegerField(unique=True)
    account_login = models.CharField(max_length=100)
    account_id = models.BigIntegerField(null=True, blank=True)  # GitHub's id; survives renames
    account_type = models.CharField(max_length=20)  # "User" or "Organization"
    suspended_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("id",)

    def __str__(self) -> str:
        return f"{self.account_login} ({self.installation_id})"


class WebhookDelivery(models.Model):
    """One GitHub webhook delivery, recorded once so redeliveries are no-ops (SPEC §9)."""

    delivery_id = models.CharField(max_length=64, unique=True)
    event = models.CharField(max_length=50)
    action = models.CharField(max_length=50, blank=True)
    outcome = models.CharField(max_length=200, blank=True)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-received_at", "-id")
        indexes = (models.Index(fields=("received_at",)),)

    def __str__(self) -> str:
        return f"{self.event}/{self.action} {self.delivery_id}"
