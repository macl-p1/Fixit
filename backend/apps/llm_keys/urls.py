from django.urls import path

from .views import LLMKeyCheckView, LLMKeyDetailView, LLMKeyListView

urlpatterns = [
    path("", LLMKeyListView.as_view(), name="llm-keys"),
    path("<int:pk>/", LLMKeyDetailView.as_view(), name="llm-key"),
    path("<int:pk>/check/", LLMKeyCheckView.as_view(), name="llm-key-check"),
]
