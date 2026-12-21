"""The global pause switch: ``manage.py intake pause --reason "..."`` / ``resume`` / ``status``."""

from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from apps.investigations.intake import intake_paused, set_paused


class Command(BaseCommand):
    help = "Pause or resume new investigations and retries (in-flight runs finish)."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("action", choices=["pause", "resume", "status"])
        parser.add_argument("--reason", default="")

    def handle(self, *args: Any, **options: Any) -> None:
        action = options["action"]
        if action == "pause":
            set_paused(True, str(options["reason"]))
        elif action == "resume":
            set_paused(False)
        paused, reason = intake_paused()
        self.stdout.write(f"intake: {'PAUSED' if paused else 'running'} {reason}".rstrip())
