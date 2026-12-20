from django.contrib import admin

from .models import SandboxRun


@admin.register(SandboxRun)
class SandboxRunAdmin(admin.ModelAdmin[SandboxRun]):
    list_display = (
        "id",
        "investigation",
        "run_number",
        "attempt_number",
        "kind",
        "status",
        "exit_code",
        "timed_out",
        "duration_ms",
        "created_at",
    )
    list_filter = ("kind", "status", "timed_out")
    raw_id_fields = ("investigation", "proposed_fix")
    readonly_fields = tuple(f.name for f in SandboxRun._meta.fields)
