from django.contrib import admin

from .models import AgentExecution, Investigation, ProposedFix, StatusChange


class StatusChangeInline(admin.TabularInline[StatusChange, Investigation]):
    model = StatusChange
    extra = 0
    fields = ("from_status", "to_status", "reason", "created_at")
    readonly_fields = fields
    can_delete = False


class FixInline(admin.TabularInline[ProposedFix, Investigation]):
    model = ProposedFix
    extra = 0
    fields = ("attempt_number", "validation_status", "exit_code", "created_at")
    readonly_fields = fields
    show_change_link = True


class ExecutionInline(admin.TabularInline[AgentExecution, Investigation]):
    model = AgentExecution
    extra = 0
    fields = ("node_name", "attempt_number", "status", "duration_ms", "started_at")
    readonly_fields = fields


@admin.register(Investigation)
class InvestigationAdmin(admin.ModelAdmin[Investigation]):
    """Read-mostly: status changes only through apps.investigations.status."""

    list_display = ("id", "repository", "workflow_name", "branch", "status", "created_at")
    list_filter = ("status",)
    search_fields = ("repository__full_name", "commit_sha")
    raw_id_fields = ("repository",)
    readonly_fields = ("status", "status_reason", "retry_count", "started_at", "completed_at")
    inlines = (StatusChangeInline, FixInline, ExecutionInline)


@admin.register(ProposedFix)
class ProposedFixAdmin(admin.ModelAdmin[ProposedFix]):
    list_display = ("id", "investigation", "attempt_number", "validation_status", "exit_code")
    raw_id_fields = ("investigation",)
