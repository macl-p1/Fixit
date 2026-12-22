"""Manual retry (POST /api/investigations/{id}/retry/) and the stuck-investigation reaper."""

from datetime import timedelta
from typing import Any

import pytest
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.agent_service import tasks as agent_tasks
from apps.investigations.models import (
    Investigation,
    StatusChange,
    ValidationStatus,
)
from apps.investigations.models import InvestigationStatus as S
from apps.investigations.status import InvalidTransition, reset_for_retry
from apps.sandbox_service.models import RunKind, RunStatus, SandboxRun
from tests.factories import (
    GitHubInstallationFactory,
    InvestigationFactory,
    OrganizationFactory,
    ProposedFixFactory,
    RepositoryFactory,
    UserFactory,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    sent: list[int] = []
    monkeypatch.setattr(agent_tasks.run_investigation, "delay", lambda pk: sent.append(pk))
    return sent


def owned_investigation(user: User, **kwargs: Any) -> Investigation:
    org = OrganizationFactory(owner=user)
    repo = RepositoryFactory(installation=GitHubInstallationFactory(organization=org))
    return InvestigationFactory(repository=repo, **kwargs)


# --- reset_for_retry ------------------------------------------------------------------------


def test_reset_for_retry_starts_a_new_run_and_keeps_history() -> None:
    inv = InvestigationFactory(
        status=S.UNABLE_TO_FIX,
        retry_count=2,
        status_reason="3 attempts failed",
        started_at=timezone.now(),
        completed_at=timezone.now(),
    )
    old_fix = ProposedFixFactory(investigation=inv, attempt_number=1)
    reset_for_retry(inv)
    inv.refresh_from_db()
    assert (inv.status, inv.retry_count, inv.run_number) == (S.PENDING, 0, 2)
    assert inv.started_at is None and inv.completed_at is None
    assert StatusChange.objects.filter(
        investigation=inv, from_status=S.UNABLE_TO_FIX, to_status=S.PENDING
    ).exists()
    assert inv.fixes.filter(pk=old_fix.pk).exists()  # earlier attempts are kept
    ProposedFixFactory(investigation=inv, run_number=2, attempt_number=1)  # no clash with run 1


@pytest.mark.parametrize("status", [S.PENDING, S.ANALYZING, S.VALIDATING, S.COMPLETED])
def test_reset_for_retry_only_from_failed_or_unable(status: S) -> None:
    with pytest.raises(InvalidTransition):
        reset_for_retry(InvestigationFactory(status=status))


# --- API -----------------------------------------------------------------------------------


def test_retry_endpoint(
    auth_api: APIClient, user: User, queued: list[int], django_capture_on_commit_callbacks: Any
) -> None:
    inv = owned_investigation(user, status=S.FAILED)
    with django_capture_on_commit_callbacks(execute=True):
        response = auth_api.post(f"/api/investigations/{inv.pk}/retry/")
    assert response.status_code == 202
    assert response.json()["status"] == "pending"
    assert queued == [inv.pk]


def test_retry_refuses_running_or_finished_work(
    auth_api: APIClient, user: User, queued: list[int]
) -> None:
    inv = owned_investigation(user, status=S.ANALYZING)
    response = auth_api.post(f"/api/investigations/{inv.pk}/retry/")
    assert response.status_code == 409
    assert queued == []


def test_retry_is_org_scoped(auth_api: APIClient, queued: list[int]) -> None:
    other = owned_investigation(UserFactory(), status=S.FAILED)
    assert auth_api.post(f"/api/investigations/{other.pk}/retry/").status_code == 404
    other.refresh_from_db()
    assert other.status == S.FAILED


def test_retry_needs_login(api: APIClient) -> None:
    assert api.post("/api/investigations/1/retry/").status_code == 403


def test_retry_is_rate_limited(
    auth_api: APIClient, user: User, queued: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    from rest_framework.throttling import ScopedRateThrottle

    # DRF reads throttle rates once at import, so override_settings can't change them.
    monkeypatch.setattr(ScopedRateThrottle, "THROTTLE_RATES", {"auth": "10/min", "retry": "2/min"})
    codes = []
    for _ in range(3):
        inv = owned_investigation(user, status=S.FAILED)
        codes.append(auth_api.post(f"/api/investigations/{inv.pk}/retry/").status_code)
    assert codes == [202, 202, 429]


# --- reaper --------------------------------------------------------------------------------


def age(inv: Investigation, minutes: int) -> None:
    past = timezone.now() - timedelta(minutes=minutes)
    Investigation.objects.filter(pk=inv.pk).update(created_at=past)
    StatusChange.objects.filter(investigation=inv).update(created_at=past)


@override_settings(STUCK_INVESTIGATION_MINUTES=30)
def test_reaper_fails_investigations_with_no_progress() -> None:
    stuck = InvestigationFactory(status=S.ANALYZING)
    StatusChange.objects.create(
        investigation=stuck, from_status=S.FETCHING_LOGS, to_status=S.ANALYZING
    )
    age(stuck, 45)
    fresh = InvestigationFactory(status=S.ANALYZING)
    StatusChange.objects.create(
        investigation=fresh, from_status=S.FETCHING_LOGS, to_status=S.ANALYZING
    )
    done = InvestigationFactory(status=S.FAILED)
    age(done, 120)

    assert agent_tasks.reap_stuck_investigations.delay().get() == 1
    stuck.refresh_from_db()
    fresh.refresh_from_db()
    assert stuck.status == S.FAILED and "no progress for 30 minutes" in stuck.status_reason
    assert fresh.status == S.ANALYZING


@override_settings(STUCK_INVESTIGATION_MINUTES=30)
def test_reaper_counts_sandbox_activity_as_progress_and_errors_dead_runs() -> None:
    inv = InvestigationFactory(status=S.VALIDATING)
    age(inv, 45)
    run = SandboxRun.objects.create(
        investigation=inv,
        run_number=1,
        attempt_number=1,
        kind=RunKind.PATCHED,
        archive="x.tar",
        check_command=[],
        install_commands=[],
        status=RunStatus.RUNNING,
        started_at=timezone.now(),
    )
    assert agent_tasks.reap_stuck_investigations.delay().get() == 0  # sandbox is busy

    SandboxRun.objects.filter(pk=run.pk).update(
        started_at=timezone.now() - timedelta(minutes=45),
        created_at=timezone.now() - timedelta(minutes=45),
    )
    assert agent_tasks.reap_stuck_investigations.delay().get() == 1
    run.refresh_from_db()
    assert run.status == RunStatus.ERROR


@override_settings(STUCK_INVESTIGATION_MINUTES=30)
def test_reaper_also_fails_a_validated_fix_that_never_got_its_pr() -> None:
    # Phase 3 parked validated fixes in `validating`; since Phase 4 they move on to a PR.
    inv = InvestigationFactory(status=S.VALIDATING)
    ProposedFixFactory(investigation=inv, validation_status=ValidationStatus.PASSED)
    age(inv, 600)
    assert agent_tasks.reap_stuck_investigations.delay().get() == 1


def test_beat_schedules_the_reaper() -> None:
    from config.celery import app

    entries = {e["task"] for e in app.conf.beat_schedule.values()}
    assert "agent.reap_stuck_investigations" in entries


def test_retry_needs_an_owner_or_admin(api: APIClient, queued: list[int]) -> None:
    """audit_1 L1: a retry is a paid run (possibly on the organization's own OpenAI key), so
    it needs the same role as connecting a repository."""
    from apps.organizations.models import OrganizationMember, Role
    from tests.factories import UserFactory

    owner = UserFactory()
    inv = owned_investigation(owner, status=S.FAILED)
    developer = UserFactory()
    OrganizationMember.objects.create(
        organization=inv.repository.organization, user=developer, role=Role.DEVELOPER
    )
    api.force_authenticate(developer)
    response = api.post(f"/api/investigations/{inv.pk}/retry/")
    assert response.status_code == 403
    assert queued == []
    inv.refresh_from_db()
    assert inv.status == S.FAILED
