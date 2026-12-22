from django.conf import settings
from django.db import models

from apps.repositories.models import Repository


class LLMKeySource(models.TextChoices):
    """Which OpenAI key paid for a run (bring-your-own keys, apps.llm_keys)."""

    PLATFORM = "platform", "BuildFix's key"
    ORGANIZATION = "organization", "Organization key"
    PERSONAL = "personal", "Individual key"


class InvestigationStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    FETCHING_LOGS = "fetching_logs", "Fetching logs"
    ANALYZING = "analyzing", "Analyzing"
    GENERATING_PATCH = "generating_patch", "Generating patch"
    VALIDATING = "validating", "Validating"
    RETRYING = "retrying", "Retrying"
    CREATING_PR = "creating_pr", "Creating PR"
    COMPLETED = "completed", "Completed"
    FAILED = "failed", "Failed"
    UNABLE_TO_FIX = "unable_to_fix", "Unable to fix"


class Investigation(models.Model):
    """One failed workflow run and everything the agent did about it (SPEC §3.3)."""

    repository = models.ForeignKey(
        Repository, on_delete=models.CASCADE, related_name="investigations"
    )
    workflow_run_id = models.BigIntegerField()
    run_attempt = models.PositiveIntegerField(default=1)
    workflow_name = models.CharField(max_length=255)
    branch = models.CharField(max_length=255)
    commit_sha = models.CharField(max_length=40)
    failure_logs = models.TextField(blank=True)  # redacted before saving

    # Only change via apps.investigations.status.transition() (CLAUDE.md conventions).
    status = models.CharField(
        max_length=20, choices=InvestigationStatus.choices, default=InvestigationStatus.PENDING
    )
    status_reason = models.CharField(max_length=500, blank=True)

    # Structured root cause analysis (SPEC §3.4)
    error_type = models.CharField(max_length=100, blank=True)
    root_cause = models.TextField(blank=True)
    affected_files = models.JSONField(default=list, blank=True)
    explanation = models.TextField(blank=True)
    confidence = models.FloatField(null=True, blank=True)

    retry_count = models.PositiveSmallIntegerField(default=0)
    run_number = models.PositiveSmallIntegerField(default=1)  # bumped by a manual retry
    # Automatic retries after transient errors since the last manual start (BUILDFIX_AUTO_RETRIES).
    auto_retries = models.PositiveSmallIntegerField(default=0)
    # Who started the current run: empty for runs from GitHub webhooks, the user for a manual
    # retry. Their individual OpenAI key (if any) pays for that run.
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # Which key paid for the current run, and whose individual key it was (never the key).
    llm_key_source = models.CharField(max_length=12, choices=LLMKeySource.choices, blank=True)
    llm_key_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-id")
        constraints = (
            # One investigation per workflow run, however many times GitHub delivers it.
            models.UniqueConstraint(
                fields=("repository", "workflow_run_id"), name="unique_investigation_per_run"
            ),
            # At most one investigation per repository is in progress (spend and sandbox
            # fairness). Enforced by the database, so concurrent starts and retries can't race.
            models.UniqueConstraint(
                fields=("repository",),
                condition=~models.Q(status__in=("completed", "failed", "unable_to_fix")),
                name="one_active_investigation_per_repository",
            ),
        )
        indexes = (models.Index(fields=("status",)), models.Index(fields=("created_at",)))

    def __str__(self) -> str:
        return f"{self.repository} run {self.workflow_run_id} [{self.status}]"


class StatusChange(models.Model):
    """Every status transition, persisted (SPEC §7)."""

    investigation = models.ForeignKey(
        Investigation, on_delete=models.CASCADE, related_name="status_changes"
    )
    from_status = models.CharField(max_length=20, choices=InvestigationStatus.choices)
    to_status = models.CharField(max_length=20, choices=InvestigationStatus.choices)
    reason = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("investigation", "id")

    def __str__(self) -> str:
        return f"{self.from_status} -> {self.to_status}"


class ValidationStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    PASSED = "passed", "Passed"  # the whole check passed with the patch
    # The targeted CI failures are fixed and nothing new fails, but tests that already failed
    # without the patch still fail. Opens a PR that says so; never counted as a full pass.
    PASSED_WITH_PREEXISTING_FAILURES = (
        "passed_with_preexisting_failures",
        "Passed; pre-existing failures remain",
    )
    FAILED = "failed", "Tests failed"
    INCONCLUSIVE = "inconclusive", "Inconclusive"  # results not reliable enough to decide
    PATCH_FAILED = "patch_failed", "Patch did not apply"
    REJECTED = "rejected", "Rejected by patch rules"


# Validation results that may become a pull request.
ACCEPTED_VALIDATION = (
    ValidationStatus.PASSED,
    ValidationStatus.PASSED_WITH_PREEXISTING_FAILURES,
)


class ProposedFix(models.Model):
    """One patch-generation attempt and its validation result."""

    investigation = models.ForeignKey(Investigation, on_delete=models.CASCADE, related_name="fixes")
    run_number = models.PositiveSmallIntegerField(default=1)
    attempt_number = models.PositiveSmallIntegerField()
    patch = models.TextField(blank=True)  # unified diff
    explanation = models.TextField(blank=True)
    files_changed = models.JSONField(default=list, blank=True)
    validation_status = models.CharField(
        max_length=40, choices=ValidationStatus.choices, default=ValidationStatus.PENDING
    )
    validation_output = models.TextField(blank=True)  # redacted stdout/stderr tail
    # Test-level comparison behind validation_status (targets fixed, pre-existing and new
    # failures, flaky tests, CI failures not reproduced). Empty for older fixes.
    validation_report = models.JSONField(default=dict, blank=True)
    exit_code = models.IntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("investigation", "run_number", "attempt_number")
        verbose_name_plural = "proposed fixes"
        constraints = (
            models.UniqueConstraint(
                fields=("investigation", "run_number", "attempt_number"),
                name="unique_fix_attempt_per_run",
            ),
        )

    def __str__(self) -> str:
        return f"fix #{self.attempt_number} for investigation {self.investigation_id}"


class ExecutionStatus(models.TextChoices):
    RUNNING = "running", "Running"
    SUCCEEDED = "succeeded", "Succeeded"
    FAILED = "failed", "Failed"


class AgentExecution(models.Model):
    """One agent node run. Summaries only: never secrets or full file contents."""

    investigation = models.ForeignKey(
        Investigation, on_delete=models.CASCADE, related_name="executions"
    )
    node_name = models.CharField(max_length=64)
    attempt_number = models.PositiveSmallIntegerField(default=1)
    status = models.CharField(
        max_length=10, choices=ExecutionStatus.choices, default=ExecutionStatus.RUNNING
    )
    input_summary = models.TextField(blank=True)
    output_summary = models.TextField(blank=True)
    error = models.TextField(blank=True)
    token_usage = models.JSONField(default=dict, blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        ordering = ("investigation", "id")

    def __str__(self) -> str:
        return f"{self.node_name} ({self.status})"


class IntakeSwitch(models.Model):
    """The global pause switch (a single row, pk=1). While paused, no investigation starts or
    retries. ``manage.py intake pause|resume`` flips it; BUILDFIX_INTAKE_PAUSED=true in the
    environment pauses regardless of this row."""

    paused = models.BooleanField(default=False)
    reason = models.CharField(max_length=200, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return "paused" if self.paused else "running"


class WaitingRun(models.Model):
    """A failed run refused only because the organization's daily limit was reached. Shown on
    the dashboard ("daily limit reached") and started by ``agent.start_waiting_runs`` once the
    24-hour window has room (field test, 2026-12-22). Not an investigation: it doesn't count
    toward the limit and has no status of its own."""

    repository = models.ForeignKey(
        Repository, on_delete=models.CASCADE, related_name="waiting_runs"
    )
    workflow_run_id = models.BigIntegerField()
    workflow_name = models.CharField(max_length=200, blank=True)
    branch = models.CharField(max_length=255, blank=True)
    commit_sha = models.CharField(max_length=40, blank=True)
    reason = models.CharField(max_length=300)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("created_at",)
        constraints = (
            models.UniqueConstraint(
                fields=("repository", "workflow_run_id"), name="one_waiting_row_per_run"
            ),
        )

    def __str__(self) -> str:
        return f"{self.repository_id}:{self.workflow_run_id} waiting"
