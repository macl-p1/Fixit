"""Start an investigation for a real failed GitHub Actions run (Phase 2 entry point).

python manage.py investigate_run --repo owner/name --run-id 123 --org 1 [--sync]
"""

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from apps.agent_service.services import InvestigationRejected, start_investigation
from apps.agent_service.tasks import run_investigation
from apps.github_integration.client import GitHubError
from apps.github_integration.factory import get_github_client
from apps.organizations.models import Organization


class Command(BaseCommand):
    help = "Investigate a failed GitHub Actions workflow run."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--repo", required=True, help="owner/name")
        parser.add_argument("--run-id", required=True, type=int)
        parser.add_argument("--org", required=True, type=int, help="Organization id")
        parser.add_argument("--sync", action="store_true", help="Run the agent in this process")

    def handle(self, *args: Any, **options: Any) -> None:
        organization = Organization.objects.filter(pk=options["org"]).first()
        if organization is None:
            raise CommandError(f"No organization with id {options['org']}")
        try:
            investigation = start_investigation(
                organization=organization,
                full_name=options["repo"],
                run_id=options["run_id"],
                github=get_github_client(),
                enqueue=not options["sync"],
            )
        except (InvestigationRejected, GitHubError, ValueError) as exc:
            raise CommandError(str(exc)) from exc

        self.stdout.write(f"Investigation {investigation.pk} ({investigation.status})")
        if options["sync"]:
            result = run_investigation.apply(args=(investigation.pk,)).get()
            investigation.refresh_from_db()
            self.stdout.write(f"Finished: {result.get('status')} — {investigation.status_reason}")
        else:
            self.stdout.write(
                f"Queued on the agent worker. Follow it at /api/investigations/{investigation.pk}/"
            )
