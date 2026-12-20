from django.db import models

from apps.investigations.models import Investigation, ProposedFix


class RunKind(models.TextChoices):
    BASELINE = "baseline", "Baseline (no patch)"
    PATCHED = "patched", "Patched"


class RunStatus(models.TextChoices):
    QUEUED = "queued", "Queued"
    RUNNING = "running", "Running"
    FINISHED = "finished", "Finished"
    ERROR = "error", "Sandbox error"


class SandboxRun(models.Model):
    """One check run in the sandbox (SPEC §3.6, §5.1). Output is redacted."""

    investigation = models.ForeignKey(
        Investigation, on_delete=models.CASCADE, related_name="sandbox_runs"
    )
    proposed_fix = models.ForeignKey(
        ProposedFix, on_delete=models.SET_NULL, null=True, blank=True, related_name="sandbox_runs"
    )
    run_number = models.PositiveSmallIntegerField(default=1)
    attempt_number = models.PositiveSmallIntegerField()
    kind = models.CharField(max_length=10, choices=RunKind.choices)
    status = models.CharField(max_length=10, choices=RunStatus.choices, default=RunStatus.QUEUED)
    archive = models.CharField(
        max_length=255
    )  # relative to SHARED_WORKSPACE_DIR; deleted after use
    check_command = models.JSONField(default=list)
    install_commands = models.JSONField(default=list)
    phase = models.CharField(max_length=10, blank=True)  # setup | install | test
    install_ok = models.BooleanField(null=True)
    exit_code = models.IntegerField(null=True, blank=True)
    timed_out = models.BooleanField(default=False)
    output_tail = models.TextField(blank=True)
    junit = models.JSONField(null=True, blank=True)
    error = models.TextField(blank=True)
    image = models.CharField(max_length=200, blank=True)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("investigation", "run_number", "attempt_number", "kind")
        constraints = (
            models.UniqueConstraint(
                fields=("investigation", "run_number", "attempt_number", "kind"),
                name="unique_sandbox_run",
            ),
        )
        indexes = (models.Index(fields=("status",)),)

    def __str__(self) -> str:
        return f"{self.kind} run, attempt {self.attempt_number} [{self.status}]"

    @property
    def is_done(self) -> bool:
        return self.status in (RunStatus.FINISHED, RunStatus.ERROR)
