"""All /api/ routes (SPEC §6)."""

from django.urls import include, path
from rest_framework.routers import DefaultRouter

from apps.github_integration.views import (
    CallbackView,
    GitHubWebhookView,
    InstallationViewSet,
    InstallView,
)
from apps.investigations.views import DashboardView, InvestigationViewSet
from apps.pull_requests.views import PullRequestViewSet
from apps.repositories.views import RepositoryViewSet

router = DefaultRouter()
router.include_root_view = False
router.register("repositories", RepositoryViewSet, basename="repository")
router.register("investigations", InvestigationViewSet, basename="investigation")
router.register("pull-requests", PullRequestViewSet, basename="pull-request")
router.register("github/installations", InstallationViewSet, basename="github-installation")

urlpatterns = [
    path("", include("apps.core.urls")),
    path("auth/", include("apps.accounts.urls")),
    path("dashboard/", DashboardView.as_view(), name="dashboard"),
    path("github/install/", InstallView.as_view(), name="github-install"),
    path("github/callback/", CallbackView.as_view(), name="github-callback"),
    path("webhooks/github/", GitHubWebhookView.as_view(), name="github-webhook"),
    path("internal/sandbox/", include("apps.sandbox_service.urls")),
    path("llm-keys/", include("apps.llm_keys.urls")),
    path("", include(router.urls)),
]
