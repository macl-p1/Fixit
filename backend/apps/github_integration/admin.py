from django.contrib import admin

from .models import GitHubInstallation


@admin.register(GitHubInstallation)
class GitHubInstallationAdmin(admin.ModelAdmin[GitHubInstallation]):
    list_display = ("account_login", "installation_id", "organization", "suspended_at")
    search_fields = ("account_login",)
    raw_id_fields = ("organization",)
