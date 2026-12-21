"""GitHub webhook handling (SPEC §9, PLAN Phase 4).

The view verifies the HMAC signature on the raw body before anything else, records each
delivery once (redeliveries are no-ops), and does only cheap database work here. Anything
that calls GitHub runs later in the ``agent.start_from_webhook`` task.
"""

import hashlib
import hmac
from typing import Any

from django.db import transaction
from django.utils import timezone

from apps.investigations.intake import intake_paused
from apps.repositories.models import Repository

from .allowlist import installation_allowed
from .client import BOT_BRANCH_PREFIX
from .models import GitHubInstallation

FAILED_CONCLUSIONS = ("failure", "timed_out")


def signature_valid(secret: str, body: bytes, header: str) -> bool:
    if not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _login(user: Any) -> str:
    return str(user.get("login", "")) if isinstance(user, dict) else ""


def handle_workflow_run(payload: dict[str, Any]) -> tuple[str, bool]:
    """Returns (outcome, queued)."""
    from apps.agent_service.services import is_bot_login
    from apps.agent_service.tasks import start_from_webhook

    if payload.get("action") != "completed":
        return f"ignored: action {payload.get('action')}", False
    run = payload.get("workflow_run") or {}
    if run.get("conclusion") not in FAILED_CONCLUSIONS:
        return f"ignored: run did not fail ({run.get('conclusion')})", False
    repo_id = _int((payload.get("repository") or {}).get("id"))
    if repo_id is None or _int(run.get("id")) is None:
        return "ignored: malformed payload", False
    repository = (
        Repository.objects.select_related("installation")
        .filter(github_repository_id=repo_id, is_active=True)
        .first()
    )
    if repository is None:
        return "ignored: repository not connected", False
    if (payload.get("installation") or {}).get("id") != repository.installation.installation_id:
        return "ignored: installation mismatch", False
    if repository.installation.suspended_at is not None:
        return "ignored: installation suspended", False
    if not installation_allowed(repository.installation):
        return "ignored: account not on the allowlist", False
    paused, _ = intake_paused()
    if paused:
        return "ignored: intake paused", False
    if str(run.get("head_branch") or "").startswith(BOT_BRANCH_PREFIX):
        return "ignored: buildfix branch", False
    if (run.get("head_repository") or {}).get("id") != repository.github_repository_id:
        return "ignored: run from a fork", False
    actors = {_login(run.get("actor")), _login(run.get("triggering_actor"))}
    if any(is_bot_login(a) for a in actors if a):
        return "ignored: run triggered by the BuildFix bot", False

    repository_pk, run_id = repository.pk, int(run["id"])
    transaction.on_commit(lambda: start_from_webhook.delay(repository_pk, run_id))
    return "queued", True


def handle_installation(payload: dict[str, Any]) -> str:
    action = str(payload.get("action", ""))
    installation_id = _int((payload.get("installation") or {}).get("id"))
    installation = (
        GitHubInstallation.objects.filter(installation_id=installation_id).first()
        if installation_id is not None
        else None
    )
    if installation is None:
        return f"ignored: unknown installation ({action})"
    if action in ("suspend", "deleted"):
        installation.suspended_at = timezone.now()
        installation.save(update_fields=["suspended_at"])
        if action == "deleted":
            installation.repositories.update(is_active=False)
        return f"installation {action}"
    if action == "unsuspend":
        installation.suspended_at = None
        installation.save(update_fields=["suspended_at"])
        return "installation unsuspend"
    return f"ignored: installation {action}"


def handle_installation_repositories(payload: dict[str, Any]) -> str:
    if payload.get("action") != "removed":
        return f"ignored: installation_repositories {payload.get('action')}"
    installation_id = _int((payload.get("installation") or {}).get("id"))
    removed = payload.get("repositories_removed") or []
    ids = [i for r in removed if isinstance(r, dict) and (i := _int(r.get("id"))) is not None]
    if installation_id is None:
        return "ignored: no installation"
    count = Repository.objects.filter(
        installation__installation_id=installation_id, github_repository_id__in=ids
    ).update(is_active=False)
    return f"disconnected {count} repositories"


def handle(event: str, payload: dict[str, Any]) -> tuple[str, bool]:
    if event == "ping":
        return "pong", False
    if event == "workflow_run":
        return handle_workflow_run(payload)
    if event == "installation":
        return handle_installation(payload), False
    if event == "installation_repositories":
        return handle_installation_repositories(payload), False
    return f"ignored: event {event}", False
