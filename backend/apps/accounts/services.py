from django.db import transaction

from apps.organizations.services import create_organization

from .invitations import RegistrationRefused, claim_invitation, mark_used, registration_mode
from .models import User


@transaction.atomic
def register_user(
    *, email: str, password: str, first_name: str = "", last_name: str = "", invite: str = ""
) -> User:
    """Create a user plus their personal organization (SPEC §7, Organization).

    REGISTRATION_MODE: ``open`` (anyone), ``invite`` (a valid, unused invitation for this email,
    consumed atomically), ``closed`` (nobody; accounts come from ``createsuperuser``).
    """
    mode = registration_mode()
    if mode == "closed":
        raise RegistrationRefused("Registration is closed.")
    invitation = claim_invitation(invite, email) if mode == "invite" else None
    user = User.objects.create_user(
        email=email, password=password, first_name=first_name, last_name=last_name
    )
    create_organization(name=f"{user.email}'s organization", owner=user)
    if invitation is not None:
        mark_used(invitation, user)
    return user
