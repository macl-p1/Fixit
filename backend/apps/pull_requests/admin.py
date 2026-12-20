from django.contrib import admin

from .models import PullRequest


@admin.register(PullRequest)
class PullRequestAdmin(admin.ModelAdmin[PullRequest]):
    list_display = ("url", "investigation", "branch_name", "status", "created_at")
    list_filter = ("status",)
    raw_id_fields = ("investigation", "proposed_fix")
