"""Organization services and the tenancy helpers every view must use (CLAUDE.md invariant 7)."""

from typing import TypeVar

from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.db import models, transaction

from apps.accounts.models import User

from .models import Organization, OrganizationMember, Role

M = TypeVar("M", bound=models.Model)


@transaction.atomic
def create_organization(*, name: str, owner: User) -> Organization:
    org = Organization.objects.create(name=name, owner=owner)
    OrganizationMember.objects.create(organization=org, user=owner, role=Role.OWNER)
    return org


ADMIN_ROLES = (Role.OWNER, Role.ADMIN)


def is_org_admin(user: AbstractBaseUser | AnonymousUser, organization_id: int) -> bool:
    """Owners and admins may install the App and connect or disconnect repositories."""
    if not user.is_authenticated:
        return False
    return OrganizationMember.objects.filter(
        organization_id=organization_id, user_id=user.pk, role__in=ADMIN_ROLES
    ).exists()


def organization_ids_for(user: AbstractBaseUser | AnonymousUser) -> models.QuerySet[Organization]:
    """IDs of every organization the user belongs to (empty for anonymous users)."""
    if not user.is_authenticated:
        return Organization.objects.none().values_list("pk", flat=True)  # type: ignore[return-value]
    return Organization.objects.filter(memberships__user_id=user.pk).values_list(  # type: ignore[return-value]
        "pk", flat=True
    )


def scope_to_user[M: models.Model](
    queryset: models.QuerySet[M], user: AbstractBaseUser | AnonymousUser, *, org_path: str
) -> models.QuerySet[M]:
    """Restrict ``queryset`` to rows owned by the user's organizations.

    ``org_path`` is the lookup from the model to its Organization (for example
    ``"repository__organization"``), or ``""`` when the queryset is of Organization itself.
    """
    if not user.is_authenticated:
        return queryset.none()
    field = f"{org_path}__in" if org_path else "pk__in"
    return queryset.filter(**{field: organization_ids_for(user)})
