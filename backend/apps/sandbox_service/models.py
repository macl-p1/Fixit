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


# The columns a sandbox result may set (``services._save``; posted by sandbox-runner through
# the job API and checked by result_schema.py). Nothing else about a run comes from a runner.
RESULT_FIELDS = (
    "status",
    "started_at",
    "image",
    "phase",
    "install_ok",
    "exit_code",
    "timed_out",
    "output_tail",
    "junit",
    "report_status",
    "test_results",
    "rerun_results",
    "error",
    "duration_ms",
    "finished_at",
    "canary",
)


class SandboxRunnerKey(models.Model):
    """A sandbox host's credential for the internal job API (Phase 6.3). Only a SHA-256 of the
    256-bit secret is stored; the runner sends ``Bearer <key_id>.<secret>``."""

    name = models.CharField(max_length=100)
    key_id = models.CharField(max_length=32, unique=True)
    secret_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    # audit_1 H4: a bound key claims only this organization's runs; null = shared pool
    # (stage 6A, the owner's repositories). Stage 6B needs every key bound.
    organization = models.ForeignKey(
        "organizations.Organization",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="sandbox_runner_keys",
    )

    def __str__(self) -> str:
        state = "revoked" if self.revoked_at else "active"
        return f"runner key {self.name} ({self.key_id}, {state})"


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
    ci_env = models.JSONField(default=dict, blank=True)  # ci_env.py: plain workflow env
    # The failing step's working-directory, relative to the repo root ("" = the root);
    # ci_env.ci_workdir, re-checked by the runner and the executor (field test S10).
    check_workdir = models.CharField(max_length=200, blank=True, default="")
    phase = models.CharField(max_length=10, blank=True)  # setup | install | test
    install_ok = models.BooleanField(null=True)
    exit_code = models.IntegerField(null=True, blank=True)
    timed_out = models.BooleanField(default=False)
    output_tail = models.TextField(blank=True)
    junit = models.JSONField(null=True, blank=True)  # aggregate counts
    # Per-test results (pytest checks). report_status says whether the JUnit report was usable;
    # test_results is null when it wasn't (and for runs from before per-test results existed),
    # which never counts as "no failures".
    report_status = models.CharField(max_length=12, blank=True, default="")
    test_results = models.JSONField(null=True, blank=True)
    # BuildFix's control test in this run (audit_2 H1): "skipped" (xfailed) when pytest ran
    # honestly, "passed"/"failed"/"error" when the repository changed how tests run or report,
    # "" when it didn't run.
    canary = models.CharField(max_length=10, blank=True, default="")
    rerun_results = models.JSONField(null=True, blank=True)  # isolated re-run of new failures
    error = models.TextField(blank=True)
    image = models.CharField(max_length=200, blank=True)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)
    # Job API leases (Phase 6.3). Only runs handed out through the API have a lease_hash; runs
    # taken by the Celery sandbox worker never do, so lease expiry never touches them.
    leased_by = models.ForeignKey(
        SandboxRunnerKey, on_delete=models.SET_NULL, null=True, blank=True, related_name="runs"
    )
    lease_hash = models.CharField(max_length=64, blank=True, default="")
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    claim_count = models.PositiveSmallIntegerField(default=0)
    archive_sha256 = models.CharField(max_length=64, blank=True, default="")
    archive_size = models.PositiveBigIntegerField(null=True, blank=True)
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

    def failing_node_ids(self) -> list[str] | None:
        """Node IDs that failed or errored, or None if this run can't be used for comparison."""
        if self.test_results is None or self.report_status != "ok":
            return None
        return [
            t["node_id"]
            for t in self.test_results
            if t.get("outcome") in ("failed", "error") and t.get("node_id")
        ]
