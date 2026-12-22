"""Bring-your-own OpenAI keys: one per organization and/or one per user, stored encrypted."""

from django.conf import settings
from django.db import models
from django.db.models import Q


class KeyScope(models.TextChoices):
    ORGANIZATION = "organization", "Organization"
    PERSONAL = "personal", "Individual"


class Provider(models.TextChoices):
    OPENAI = "openai", "OpenAI"
    OPENROUTER = "openrouter", "OpenRouter"
    NVIDIA = "nvidia", "NVIDIA"


class LLMKey(models.Model):
    """An OpenAI API key a user brought. Only AES-256-GCM ciphertext is stored (crypto.py),
    bound to its owner; the plaintext is never stored, returned, logged or put in agent state.
    Organization keys pay for every investigation in that organization; an individual key
    pays for the runs its user starts or retries."""

    scope = models.CharField(max_length=12, choices=KeyScope.choices)
    organization = models.ForeignKey(
        "organizations.Organization",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="llm_keys",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="llm_keys",
    )
    provider = models.CharField(max_length=16, choices=Provider.choices, default=Provider.OPENAI)
    # OpenRouter and NVIDIA: the model ID runs use (e.g. "z-ai/glm-5.3:free"). OpenAI keys use
    # BUILDFIX_LLM_MODEL.
    model = models.CharField(max_length=200, blank=True)
    # Optional stronger model for root cause and patch ("" = ``model`` for every step).
    strong_model = models.CharField(max_length=200, blank=True)
    ciphertext = models.BinaryField()
    last4 = models.CharField(max_length=4)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_checked_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=300, blank=True)

    class Meta:
        constraints = (
            models.CheckConstraint(
                condition=(
                    Q(scope="organization", organization__isnull=False, user__isnull=True)
                    | Q(scope="personal", user__isnull=False, organization__isnull=True)
                ),
                name="llmkey_one_owner_matching_scope",
            ),
            models.UniqueConstraint(
                fields=["organization"],
                condition=Q(organization__isnull=False),
                name="llmkey_one_per_organization",
            ),
            models.UniqueConstraint(
                fields=["user"], condition=Q(user__isnull=False), name="llmkey_one_per_user"
            ),
        )

    def __str__(self) -> str:
        return f"{self.get_scope_display()} OpenAI key {self.display}"

    def __repr__(self) -> str:
        return f"<LLMKey {self.pk} {self.scope} {self.display}>"

    @property
    def owner_label(self) -> str:
        """The associated data the ciphertext is bound to."""
        if self.scope == KeyScope.ORGANIZATION:
            return f"org:{self.organization_id}"
        return f"user:{self.user_id}"

    @property
    def display(self) -> str:
        prefix = {Provider.OPENROUTER: "sk-or-…", Provider.NVIDIA: "nvapi-…"}.get(
            Provider(self.provider), "sk-…"
        )
        return f"{prefix}{self.last4}"
