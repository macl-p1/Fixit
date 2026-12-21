"""Create a single-use registration link for the private beta (REGISTRATION_MODE=invite)."""

from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.core.validators import validate_email

from apps.accounts.invitations import create_invitation


class Command(BaseCommand):
    help = "Create an invitation and print its one-time registration link."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("email")
        parser.add_argument("--days", type=int, default=7)

    def handle(self, *args: Any, **options: Any) -> None:
        email = str(options["email"])
        try:
            validate_email(email)
        except ValidationError as exc:
            raise CommandError("not a valid email address") from exc
        days = int(options["days"])
        if not 1 <= days <= 30:
            raise CommandError("--days must be between 1 and 30")
        _, token = create_invitation(email, days=days)
        base = (settings.FRONTEND_URL or "").rstrip("/")
        self.stdout.write(f"Invitation for {email.lower()} (single use, {days} days):")
        self.stdout.write(f"{base}/register?invite={token}" if base else token)
