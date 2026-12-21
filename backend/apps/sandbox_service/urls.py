from django.urls import path

from .runner_views import ClaimView, HeartbeatView, ResultView

urlpatterns = [
    path("claim/", ClaimView.as_view(), name="sandbox-claim"),
    path("heartbeat/", HeartbeatView.as_view(), name="sandbox-heartbeat"),
    path("result/", ResultView.as_view(), name="sandbox-result"),
]
