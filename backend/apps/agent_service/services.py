"""Starting and executing investigations. Phase 4's webhook will call ``start_investigation``."""

import logging
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, transaction

from apps.github_integration.allowlist import installation_allowed
from apps.github_integration.client import (
    BOT_BRANCH_PREFIX,
    GitHubError,
    InstallationInfo,
    RepositoryInfo,
    WorkflowRun,
)
from apps.github_integration.models import GitHubInstallation
from apps.investigations.intake import IntakeRefused, check_intake, intake_paused
from apps.investigations.models import Investigation, WaitingRun
from apps.investigations.models import InvestigationStatus as S
from apps.investigations.status import FINAL_STATUSES, transition
from apps.organizations.models import Organization
from apps.repositories.models import Repository

from .redact import redact
from .runner import default_deps, run_agent

logger = logging.getLogger(__name__)


class InvestigationRejected(Exception):
    """This workflow run must not be investigated (SPEC §9 guards), or not right now.

    ``code`` is the intake gate's reason code when the gate refused it (e.g. "daily_limit"),
    and ``run`` the workflow run that was fetched, so a caller can let it wait."""

    def __init__(self, message: str, *, code: str = "", run: WorkflowRun | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.run = run


DAILY_LIMIT = "daily_limit"
WAITING_RUN_MAX_AGE = timedelta(days=7)


def wait_for_capacity(repository: Repository, exc: InvestigationRejected) -> bool:
    """Record a run refused by the daily limit so it shows on the dashboard and starts later.
    Returns whether it was recorded (only daily-limit refusals with a fetched run are)."""
    run = exc.run
    if exc.code != DAILY_LIMIT or run is None:
        return False
    WaitingRun.objects.update_or_create(
        repository=repository,
        workflow_run_id=run.id,
        defaults={
            "workflow_name": run.name[:200],
            "branch": run.head_branch[:255],
            "commit_sha": run.head_sha[:40],
            "reason": redact(str(exc))[:300],
        },
    )
    return True


def start_waiting_runs(github: Any) -> int:
    """Start runs that waited for the daily limit, oldest first, through the normal start path
    (so the limit, the one-per-repository rule and the pause switch all apply). A run that has
    an investigation by now, no longer qualifies, or is over a week old is removed. Returns how
    many investigations were started."""
    from django.utils import timezone

    WaitingRun.objects.filter(created_at__lt=timezone.now() - WAITING_RUN_MAX_AGE).delete()
    if intake_paused()[0]:
        return 0
    started = 0
    full: set[int] = set()  # organizations still at their limit in this pass
    rows = WaitingRun.objects.select_related(
        "repository__installation", "repository__organization"
    ).filter(repository__is_active=True, repository__installation__suspended_at__isnull=True)
    for row in rows:
        repo = row.repository
        if repo.organization_id in full:
            continue
        if Investigation.objects.filter(
            repository=repo, workflow_run_id=row.workflow_run_id
        ).exists():
            row.delete()
            continue
        try:
            start_for_repository(repo, run_id=row.workflow_run_id, github=github)
        except InvestigationRejected as exc:
            if exc.code == DAILY_LIMIT:
                full.add(repo.organization_id)
            elif not exc.code:  # the run itself no longer qualifies (fork, not failed, bot...)
                row.delete()
            continue  # repository busy, paused, allowlist: try again later
        except GitHubError as exc:
            if exc.status == 404:
                row.delete()
            logger.warning("waiting run %s on %s: %s", row.workflow_run_id, repo.full_name, exc)
            continue
        row.delete()
        started += 1
        logger.info("started waiting run %s on %s", row.workflow_run_id, repo.full_name)
    return started


def _check_run(run: WorkflowRun) -> None:
    if run.status != "completed" or run.conclusion not in ("failure", "timed_out"):
        raise InvestigationRejected(
            f"Workflow run did not fail (status {run.status}, conclusion {run.conclusion})."
        )
    if run.is_from_fork:
        raise InvestigationRejected("Runs from forks are not investigated.")
    if run.head_branch.startswith(BOT_BRANCH_PREFIX):
        raise InvestigationRejected("Runs on BuildFix's own branches are not investigated.")
    if any(is_bot_login(login) for login in (run.actor_login, *run.actor_logins)):
        raise InvestigationRejected("Runs triggered by BuildFix itself are not investigated.")


def is_bot_login(login: str) -> bool:
    slug = str(settings.GITHUB_APP_SLUG)
    return bool(slug) and login.lower() == f"{slug}[bot]".lower()


@transaction.atomic
def start_investigation(
    *, organization: Organization, full_name: str, run_id: int, github: Any, enqueue: bool = True
) -> Investigation:
    """Create (or reuse) the investigation for a failed run and queue the agent for it."""
    info: InstallationInfo = github.get_repo_installation(full_name)
    installation, _ = GitHubInstallation.objects.get_or_create(
        installation_id=info.id,
        defaults={
            "organization": organization,
            "account_login": info.account_login,
            "account_type": info.account_type,
        },
    )
    if installation.organization_id != organization.pk:
        raise InvestigationRejected("This GitHub installation is linked to another organization.")

    repo_info: RepositoryInfo = github.get_repository(info.id, full_name)
    repository, _ = Repository.objects.get_or_create(
        github_repository_id=repo_info.id,
        defaults={
            "organization": organization,
            "installation": installation,
            "name": repo_info.name,
            "full_name": repo_info.full_name,
            "default_branch": repo_info.default_branch,
        },
    )
    if repository.organization_id != organization.pk:
        raise InvestigationRejected("This repository is connected to another organization.")
    return start_for_repository(repository, run_id=run_id, github=github, enqueue=enqueue)


@transaction.atomic
def start_for_repository(
    repository: Repository, *, run_id: int, github: Any, enqueue: bool = True
) -> Investigation:
    """Create (or reuse) the investigation for a failed run of a known repository."""
    run: WorkflowRun = github.get_workflow_run(
        repository.installation.installation_id, repository.full_name, run_id
    )
    _check_run(run)
    existing = Investigation.objects.filter(repository=repository, workflow_run_id=run.id).first()
    if existing is not None:  # redelivery: nothing new starts, nothing is counted
        return existing
    try:
        check_intake(repository)  # pause, allowlist, one active per repo, daily cap (locked)
    except IntakeRefused as exc:
        raise InvestigationRejected(str(exc), code=exc.code, run=run) from exc
    try:
        with transaction.atomic():
            investigation = Investigation.objects.create(
                repository=repository,
                workflow_run_id=run.id,
                run_attempt=run.run_attempt,
                workflow_name=run.name,
                branch=run.head_branch,
                commit_sha=run.head_sha,
            )
            created = True
    except IntegrityError as exc:
        # A concurrent delivery created this run's investigation first, or another
        # investigation became active in the meantime (one_active_investigation_per_repository).
        same_run = Investigation.objects.filter(
            repository=repository, workflow_run_id=run.id
        ).first()
        if same_run is None:
            raise InvestigationRejected(
                "BuildFix is already working on another failure in this repository."
            ) from exc
        investigation, created = same_run, False

    if created and enqueue:
        from .tasks import run_investigation

        pk = investigation.pk
        transaction.on_commit(lambda: run_investigation.delay(pk))
    return investigation


def _refuse_fresh_start(investigation_id: int) -> str:
    """A queued investigation that hasn't started yet doesn't start while intake is paused or
    its account is off the allowlist (in-flight ones finish). Empty string = go ahead."""
    investigation = (
        Investigation.objects.select_related("repository__installation")
        .filter(pk=investigation_id)
        .first()
    )
    if investigation is None or investigation.status != S.PENDING:
        return ""
    paused, reason = intake_paused()
    if paused:
        return f"Not started: BuildFix is paused. {reason}".strip()
    if not installation_allowed(investigation.repository.installation):
        return "Not started: the repository's GitHub account isn't on the allowlist."
    return ""


def mark_failed(investigation_id: int, reason: str) -> None:
    investigation = Investigation.objects.get(pk=investigation_id)
    if investigation.status not in FINAL_STATUSES:
        transition(investigation, S.FAILED, reason=redact(reason)[:500])


def execute_investigation(investigation_id: int) -> dict[str, Any]:
    """Run or resume the agent. Configuration problems fail the investigation visibly."""
    refusal = _refuse_fresh_start(investigation_id)
    if refusal:
        mark_failed(investigation_id, refusal)
        return {"status": S.FAILED}
    # Which OpenAI key pays for this run (bring-your-own keys): a chosen key that can't be used
    # fails the run clearly; there is never a fallback to another key.
    from apps.llm_keys.services import KeyUnusable, resolve_for

    investigation = Investigation.objects.select_related("repository").get(pk=investigation_id)
    try:
        key = resolve_for(investigation)
    except KeyUnusable as exc:
        mark_failed(investigation_id, str(exc))
        return {"status": S.FAILED}
    Investigation.objects.filter(pk=investigation_id).update(
        llm_key_source=key.source, llm_key_user_id=key.user_id
    )
    try:
        deps = default_deps(key)
    except ImproperlyConfigured as exc:
        mark_failed(investigation_id, f"Agent is not configured: {exc}")
        return {"status": S.FAILED}
    # If the graph paused for the sandbox but the sandbox already finished (its wake-up can
    # arrive while this task still holds the lock and gets dropped), resume right away.
    for _ in range(3):
        result = run_agent(investigation_id, deps=deps)
        if "__interrupt__" not in result or not _sandbox_done(investigation_id):
            break
    status = Investigation.objects.values_list("status", flat=True).get(pk=investigation_id)
    return {
        "status": status,
        "skipped": bool(result.get("skipped")),
        "waiting": "__interrupt__" in result,
    }


def _sandbox_done(investigation_id: int) -> bool:
    from apps.sandbox_service.models import RunStatus, SandboxRun

    inv = Investigation.objects.get(pk=investigation_id)
    runs = SandboxRun.objects.filter(
        investigation=inv, run_number=inv.run_number, attempt_number=inv.retry_count + 1
    )
    return (
        runs.exists() and not runs.filter(status__in=[RunStatus.QUEUED, RunStatus.RUNNING]).exists()
    )


def schedule_auto_retry(investigation_id: int, reason: str) -> bool:
    """Start a run that failed from a transient error again, after a growing delay (30 s,
    60 s, 120 s...), at most BUILDFIX_AUTO_RETRIES times since the last manual start. Goes
    through the same intake gate as a manual retry (pause switch, allowlist, one active run
    per repository, daily cap). Returns whether a retry was scheduled."""
    from apps.investigations.status import InvalidTransition, StaleStatus, reset_for_retry

    from .tasks import run_investigation

    limit = int(settings.BUILDFIX_AUTO_RETRIES)
    try:
        with transaction.atomic():
            inv = (
                Investigation.objects.select_for_update()
                .select_related("repository")
                .get(pk=investigation_id)
            )
            if inv.status != S.FAILED or inv.auto_retries >= limit:
                return False
            check_intake(inv.repository, retrying=inv.pk)
            number = inv.auto_retries + 1
            reset_for_retry(
                inv,
                reason=f"Automatic retry {number} of {limit} after an error: {redact(reason)}",
            )
            Investigation.objects.filter(pk=inv.pk).update(auto_retries=number)
            delay = int(settings.BUILDFIX_AUTO_RETRY_DELAY_SECONDS) * 2 ** (number - 1)
            pk = inv.pk
            transaction.on_commit(lambda: run_investigation.apply_async((pk,), countdown=delay))
    except (IntakeRefused, IntegrityError, InvalidTransition, StaleStatus) as exc:
        logger.info("investigation %s: no automatic retry (%s)", investigation_id, exc)
        return False
    logger.info("investigation %s: automatic retry %s of %s in %ss", pk, number, limit, delay)
    return True


def poll_missed_failures(github: Any) -> int:
    """Start investigations for recent failed runs that have none (item 5: webhooks can be lost,
    e.g. a dropped relay). Each run takes the normal start path, so forks, bot runs, BuildFix's
    branches and the intake gate apply. Returns how many investigations were started."""
    from datetime import timedelta

    from django.utils import timezone

    paused, _ = intake_paused()
    if paused:
        return 0
    since = timezone.now() - timedelta(minutes=int(settings.BUILDFIX_MISSED_RUN_LOOKBACK_MINUTES))
    started = 0
    repos = Repository.objects.filter(
        is_active=True, installation__suspended_at__isnull=True
    ).select_related("installation")
    for repo in repos:
        if not installation_allowed(repo.installation):
            continue
        try:
            run_ids = github.list_recent_failed_runs(
                repo.installation.installation_id, repo.full_name, since
            )
        except GitHubError as exc:
            logger.warning("polling %s for missed failures: %s", repo.full_name, exc)
            continue
        known = set(
            Investigation.objects.filter(repository=repo, workflow_run_id__in=run_ids).values_list(
                "workflow_run_id", flat=True
            )
        )
        for run_id in run_ids:
            if run_id in known:
                continue
            try:
                start_for_repository(repo, run_id=run_id, github=github)
            except InvestigationRejected as exc:
                waiting = wait_for_capacity(repo, exc)
                logger.info(
                    "missed run %s on %s not started%s: %s",
                    run_id,
                    repo.full_name,
                    " (waiting for the daily limit)" if waiting else "",
                    exc,
                )
                continue
            except GitHubError as exc:
                logger.info("missed run %s on %s not started: %s", run_id, repo.full_name, exc)
                continue
            logger.info("started missed run %s on %s", run_id, repo.full_name)
            started += 1
    return started
