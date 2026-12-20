"""All /api/ routes (SPEC §6)."""

from django.urls import include, path
from rest_framework.routers import DefaultRouter

from apps.investigations.views import DashboardView, InvestigationViewSet
from apps.pull_requests.views import PullRequestViewSet
from apps.repositories.views import RepositoryViewSet

router = DefaultRouter()
router.include_root_view = False
router.register("repositories", RepositoryViewSet, basename="repository")
router.register("investigations", InvestigationViewSet, basename="investigation")
router.register("pull-requests", PullRequestViewSet, basename="pull-request")

urlpatterns = [
    path("", include("apps.core.urls")),
    path("auth/", include("apps.accounts.urls")),
    path("dashboard/", DashboardView.as_view(), name="dashboard"),
    path("", include(router.urls)),
]
