from django.apps import AppConfig


class AgentServiceConfig(AppConfig):
    name = "apps.agent_service"
    label = "agent_service"

    def ready(self) -> None:
        from . import checks  # noqa: F401 - registers the startup checks
