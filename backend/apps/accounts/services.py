from django.db import transaction

from apps.organizations.services import create_organization

from .models import User


@transaction.atomic
def register_user(*, email: str, password: str) -> User:
    """Create a user plus their personal organization (SPEC §7, Organization)."""
    user = User.objects.create_user(email=email, password=password)
    create_organization(name=f"{user.email}'s organization", owner=user)
    return user
