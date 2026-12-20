"""Auth endpoints (SPEC §9): session cookie + CSRF, email/password."""

import pytest
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.organizations.models import OrganizationMember, Role
from tests.factories import UserFactory

pytestmark = pytest.mark.django_db

STRONG = "plum-river-42-quartz"


def get_csrf(client: APIClient) -> str:
    response = client.get("/api/auth/csrf/")
    assert response.status_code == 200
    return str(client.cookies["csrftoken"].value)


def test_register_creates_user_personal_org_and_logs_in(api: APIClient) -> None:
    response = api.post(
        "/api/auth/register/", {"email": "New@Example.com", "password": STRONG}, format="json"
    )
    assert response.status_code == 201
    body = response.json()
    assert body["email"] == "new@example.com"
    assert "password" not in body

    user = User.objects.get(email="new@example.com")
    membership = OrganizationMember.objects.get(user=user)
    assert membership.role == Role.OWNER
    assert body["organizations"] == [
        {"id": membership.organization_id, "name": membership.organization.name, "role": "owner"}
    ]
    assert api.get("/api/auth/me/").status_code == 200  # session is live


def test_register_rejects_duplicate_email(api: APIClient) -> None:
    UserFactory(email="taken@example.com")
    response = api.post(
        "/api/auth/register/", {"email": "TAKEN@example.com", "password": STRONG}, format="json"
    )
    assert response.status_code == 400
    assert "email" in response.json()


def test_register_rejects_weak_password(api: APIClient) -> None:
    response = api.post(
        "/api/auth/register/", {"email": "a@example.com", "password": "123"}, format="json"
    )
    assert response.status_code == 400
    assert "password" in response.json()
    assert not User.objects.filter(email="a@example.com").exists()


def test_login_and_logout(api: APIClient, user: User, password: str) -> None:
    response = api.post(
        "/api/auth/login/", {"email": user.email.upper(), "password": password}, format="json"
    )
    assert response.status_code == 200
    assert response.json()["email"] == user.email
    assert api.get("/api/auth/me/").status_code == 200

    assert api.post("/api/auth/logout/").status_code == 204
    assert api.get("/api/auth/me/").status_code == 403


def test_login_wrong_password_gives_generic_error(api: APIClient, user: User) -> None:
    wrong = api.post("/api/auth/login/", {"email": user.email, "password": "nope"}, format="json")
    unknown = api.post(
        "/api/auth/login/", {"email": "ghost@example.com", "password": "nope"}, format="json"
    )
    assert wrong.status_code == unknown.status_code == 400
    assert wrong.json() == unknown.json()  # no user enumeration


def test_login_is_rate_limited(api: APIClient, user: User) -> None:
    codes = [
        api.post(
            "/api/auth/login/", {"email": user.email, "password": "bad"}, format="json"
        ).status_code
        for _ in range(11)
    ]
    assert codes[:10] == [400] * 10
    assert codes[10] == 429


def test_login_requires_csrf_token(csrf_api: APIClient, user: User, password: str) -> None:
    payload = {"email": user.email, "password": password}
    assert csrf_api.post("/api/auth/login/", payload, format="json").status_code == 403

    token = get_csrf(csrf_api)
    response = csrf_api.post("/api/auth/login/", payload, format="json", HTTP_X_CSRFTOKEN=token)
    assert response.status_code == 200


def test_register_requires_csrf_token(csrf_api: APIClient) -> None:
    payload = {"email": "c@example.com", "password": STRONG}
    assert csrf_api.post("/api/auth/register/", payload, format="json").status_code == 403


def test_me_requires_auth(api: APIClient) -> None:
    assert api.get("/api/auth/me/").status_code == 403


def test_me_patch_updates_names_but_not_email(auth_api: APIClient, user: User) -> None:
    response = auth_api.patch(
        "/api/auth/me/",
        {"first_name": "Ada", "last_name": "Lovelace", "email": "evil@example.com"},
        format="json",
    )
    assert response.status_code == 200
    user.refresh_from_db()
    assert (user.first_name, user.last_name) == ("Ada", "Lovelace")
    assert user.email != "evil@example.com"
