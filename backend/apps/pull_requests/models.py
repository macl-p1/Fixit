from django.db import models

from apps.investigations.models import Investigation, ProposedFix


class PullRequestStatus(models.TextChoices):
    OPEN = "open", "Open"
    MERGED = "merged", "Merged"
    CLOSED = "closed", "Closed"


class PullRequest(models.Model):
    """The PR opened for a validated fix. One per investigation (SPEC §3.7)."""

    investigation = models.OneToOneField(
        Investigation, on_delete=models.CASCADE, related_name="pull_request"
    )
    proposed_fix = models.ForeignKey(
        ProposedFix, on_delete=models.PROTECT, related_name="pull_requests"
    )
    number = models.PositiveIntegerField()
    url = models.URLField()
    branch_name = models.CharField(max_length=255)
    base_branch = models.CharField(max_length=255)
    status = models.CharField(
        max_length=10, choices=PullRequestStatus.choices, default=PullRequestStatus.OPEN
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-id")

    def __str__(self) -> str:
        return self.url
