"""Organizations, membership and tenancy helpers (SPEC §7, invariant 7)."""

import pytest
from django.db import IntegrityError

from apps.accounts.models import User
from apps.organizations.models import Organization, OrganizationMember, Role
from apps.organizations.services import (
    create_organization,
    organization_ids_for,
    scope_to_user,
)


def make_user(email: str) -> User:
    return User.objects.create_user(email=email, password="pw-123456!")


@pytest.mark.django_db
def test_create_organization_makes_creator_the_owner() -> None:
    alice = make_user("alice@example.com")
    org = create_organization(name="Acme", owner=alice)
    assert org.owner == alice
    membership = OrganizationMember.objects.get(organization=org, user=alice)
    assert membership.role == Role.OWNER


@pytest.mark.django_db
def test_user_cannot_be_member_twice() -> None:
    alice = make_user("alice@example.com")
    org = create_organization(name="Acme", owner=alice)
    with pytest.raises(IntegrityError):
        OrganizationMember.objects.create(organization=org, user=alice, role=Role.DEVELOPER)


@pytest.mark.django_db
def test_organization_ids_for_returns_only_memberships() -> None:
    alice = make_user("alice@example.com")
    bob = make_user("bob@example.com")
    acme = create_organization(name="Acme", owner=alice)
    globex = create_organization(name="Globex", owner=bob)
    OrganizationMember.objects.create(organization=globex, user=alice, role=Role.DEVELOPER)
    initech = create_organization(name="Initech", owner=bob)

    assert set(organization_ids_for(alice)) == {acme.pk, globex.pk}
    assert initech.pk not in set(organization_ids_for(alice))


@pytest.mark.django_db
def test_scope_to_user_filters_through_a_lookup_path() -> None:
    alice = make_user("alice@example.com")
    bob = make_user("bob@example.com")
    acme = create_organization(name="Acme", owner=alice)
    create_organization(name="Globex", owner=bob)

    scoped = scope_to_user(Organization.objects.all(), alice, org_path="")
    assert list(scoped) == [acme]

    members = scope_to_user(OrganizationMember.objects.all(), alice, org_path="organization")
    assert {m.user.email for m in members} == {"alice@example.com"}


@pytest.mark.django_db
def test_scope_to_user_returns_nothing_for_anonymous() -> None:
    from django.contrib.auth.models import AnonymousUser

    alice = make_user("alice@example.com")
    create_organization(name="Acme", owner=alice)
    assert list(scope_to_user(Organization.objects.all(), AnonymousUser(), org_path="")) == []
