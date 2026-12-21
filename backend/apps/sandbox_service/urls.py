from django.urls import path

from .runner_views import ClaimView, HeartbeatView

urlpatterns = [
    path("claim/", ClaimView.as_view(), name="sandbox-claim"),
    path("heartbeat/", HeartbeatView.as_view(), name="sandbox-heartbeat"),
]
