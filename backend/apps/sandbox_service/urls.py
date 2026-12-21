from django.urls import path

from .runner_views import ArchiveView, ClaimView, HeartbeatView, ReleaseView, ResultView

urlpatterns = [
    path("claim/", ClaimView.as_view(), name="sandbox-claim"),
    path("heartbeat/", HeartbeatView.as_view(), name="sandbox-heartbeat"),
    path("result/", ResultView.as_view(), name="sandbox-result"),
    path("release/", ReleaseView.as_view(), name="sandbox-release"),
    path("archive/", ArchiveView.as_view(), name="sandbox-archive"),
]
