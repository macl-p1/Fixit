import pytest
from django.core.cache import cache
from rest_framework.test import APIClient

from apps.accounts.models import User
from tests.factories import PASSWORD, UserFactory


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    from apps.agent_service.runner import reset_memory_checkpoints

    cache.clear()  # throttle counters live in the cache
    reset_memory_checkpoints()  # IDs are reused between tests; checkpoints must not be


@pytest.fixture
def api() -> APIClient:
    return APIClient()


@pytest.fixture
def csrf_api() -> APIClient:
    """A client that enforces CSRF like a real browser session would."""
    return APIClient(enforce_csrf_checks=True)


@pytest.fixture
def user(db: None) -> User:
    return UserFactory()


@pytest.fixture
def password() -> str:
    return PASSWORD


@pytest.fixture
def auth_api(api: APIClient, user: User) -> APIClient:
    api.force_authenticate(user)
    return api
