"""Small API additions the frontend needs (PLAN Phase 5)."""

from typing import Any

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.investigations.models import InvestigationStatus as S
from tests.factories import (
    GitHubInstallationFactory,
    InvestigationFactory,
    OrganizationFactory,
    RepositoryFactory,
)

pytestmark = pytest.mark.django_db

STRONG = "plum-river-42-quartz"


def test_register_accepts_optional_names(api: APIClient) -> None:
    response = api.post(
        "/api/auth/register/",
        {"email": "ada@example.com", "password": STRONG, "first_name": "Ada", "last_name": ""},
        format="json",
    )
    assert response.status_code == 201, response.content
    assert response.json()["first_name"] == "Ada"
    user = User.objects.get(email="ada@example.com")
    assert (user.first_name, user.last_name) == ("Ada", "")


def test_register_without_names_still_works(api: APIClient) -> None:
    response = api.post(
        "/api/auth/register/", {"email": "bo@example.com", "password": STRONG}, format="json"
    )
    assert response.status_code == 201
    assert response.json()["first_name"] == ""


def test_repositories_carry_count_and_latest_status(auth_api: APIClient, user: User) -> None:
    org = OrganizationFactory(owner=user)
    inst = GitHubInstallationFactory(organization=org)
    busy = RepositoryFactory(installation=inst)
    quiet = RepositoryFactory(installation=inst)
    now = timezone.now()
    old = InvestigationFactory(repository=busy, status=S.COMPLETED)
    new = InvestigationFactory(repository=busy, status=S.VALIDATING)
    type(old).objects.filter(pk=old.pk).update(created_at=now - timezone.timedelta(hours=1))
    type(new).objects.filter(pk=new.pk).update(created_at=now)

    rows: dict[int, Any] = {
        r["id"]: r for r in auth_api.get("/api/repositories/").json()["results"]
    }
    assert rows[busy.pk]["investigation_count"] == 2
    assert rows[busy.pk]["latest_status"] == "validating"
    assert rows[quiet.pk]["investigation_count"] == 0
    assert rows[quiet.pk]["latest_status"] is None
    detail = auth_api.get(f"/api/repositories/{busy.pk}/").json()
    assert detail["investigation_count"] == 2


def test_investigation_detail_exposes_run_numbers(auth_api: APIClient, user: User) -> None:
    from apps.investigations.models import ProposedFix

    org = OrganizationFactory(owner=user)
    repo = RepositoryFactory(installation=GitHubInstallationFactory(organization=org))
    inv = InvestigationFactory(repository=repo, status=S.VALIDATING, run_number=2)
    ProposedFix.objects.create(investigation=inv, run_number=1, attempt_number=1, patch="")
    ProposedFix.objects.create(investigation=inv, run_number=2, attempt_number=1, patch="")
    body = auth_api.get(f"/api/investigations/{inv.pk}/").json()
    assert body["run_number"] == 2
    assert sorted(f["run_number"] for f in body["fixes"]) == [1, 2]
