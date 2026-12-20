from django.contrib import admin

from .models import GitHubInstallation, WebhookDelivery


@admin.register(GitHubInstallation)
class GitHubInstallationAdmin(admin.ModelAdmin[GitHubInstallation]):
    list_display = ("account_login", "installation_id", "organization", "suspended_at")
    search_fields = ("account_login",)
    raw_id_fields = ("organization",)


@admin.register(WebhookDelivery)
class WebhookDeliveryAdmin(admin.ModelAdmin[WebhookDelivery]):
    list_display = ("delivery_id", "event", "action", "outcome", "received_at")
    list_filter = ("event",)
    search_fields = ("delivery_id",)
