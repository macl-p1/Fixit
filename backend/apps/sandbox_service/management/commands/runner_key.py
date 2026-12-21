"""Manage sandbox runner keys (Phase 6.3 job API).

manage.py runner_key create <name>    prints the key once; store it in SSM, not in a file
manage.py runner_key list             key IDs, names, last use; never secrets
manage.py runner_key revoke <key_id>  stops it working at once and re-queues the runs it holds
"""

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from apps.sandbox_service.models import SandboxRunnerKey
from apps.sandbox_service.runner_auth import create_runner_key


class Command(BaseCommand):
    help = "Create, list or revoke sandbox runner keys."

    def add_arguments(self, parser: CommandParser) -> None:
        sub = parser.add_subparsers(dest="action", required=True)
        create = sub.add_parser("create")
        create.add_argument("name")
        sub.add_parser("list")
        revoke = sub.add_parser("revoke")
        revoke.add_argument("key_id")

    def handle(self, *args: Any, **options: Any) -> None:
        action = options["action"]
        if action == "create":
            name = str(options["name"]).strip()
            if not name or len(name) > 100:
                raise CommandError("name must be 1-100 characters")
            row, token = create_runner_key(name)
            self.stdout.write(f"Runner key {row.key_id} for {name}. Shown once; store it now:")
            self.stdout.write(token)
        elif action == "list":
            for key in SandboxRunnerKey.objects.order_by("created_at"):
                state = f"revoked {key.revoked_at:%Y-%m-%d}" if key.revoked_at else "active"
                used = f"{key.last_used_at:%Y-%m-%d %H:%M}" if key.last_used_at else "never"
                self.stdout.write(f"{key.key_id}  {key.name}  {state}  last used {used}")
        else:
            from apps.sandbox_service.leases import revoke_key

            try:
                released = revoke_key(options["key_id"])
            except SandboxRunnerKey.DoesNotExist:
                raise CommandError("no active key with that ID") from None
            plural = "" if released == 1 else "s"
            self.stdout.write(
                f"Revoked {options['key_id']}; {released} lease{plural} released "
                "(those runs are queued again)."
            )
