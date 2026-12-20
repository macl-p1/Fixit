import pytest
from django.test import Client

from tests.factories import AgentExecutionFactory, PullRequestFactory, UserFactory

pytestmark = pytest.mark.django_db

PAGES = [
    "accounts/user",
    "organizations/organization",
    "github_integration/githubinstallation",
    "repositories/repository",
    "investigations/investigation",
    "investigations/proposedfix",
    "pull_requests/pullrequest",
    "sandbox_service/sandboxrun",
]


@pytest.mark.parametrize("page", PAGES)
def test_admin_pages_render(client: Client, page: str) -> None:
    pr = PullRequestFactory()
    AgentExecutionFactory(investigation=pr.investigation)
    client.force_login(UserFactory(is_staff=True, is_superuser=True))
    assert client.get(f"/admin/{page}/").status_code == 200
    change = f"/admin/investigations/investigation/{pr.investigation.pk}/change/"
    assert client.get(change).status_code == 200
