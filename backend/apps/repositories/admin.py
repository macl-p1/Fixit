from django.contrib import admin

from .models import Repository


@admin.register(Repository)
class RepositoryAdmin(admin.ModelAdmin[Repository]):
    list_display = ("full_name", "organization", "default_branch", "is_active", "created_at")
    list_filter = ("is_active",)
    search_fields = ("full_name",)
    raw_id_fields = ("organization", "installation")
