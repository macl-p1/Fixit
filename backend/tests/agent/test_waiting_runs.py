"""Runs refused because of the daily limit wait on the dashboard ("daily limit reached") and
start on their own once the 24-hour window has room (field test, 2026-12-22: S9 and S12 were
refused, invisible, and polling forgot them after 60 minutes)."""

from datetime import timedelta
from typing import Any

import pytest
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.agent_service import tasks as agent_tasks
from apps.agent_service.services import poll_missed_failures, start_waiting_runs
from apps.investigations.models import Investigation, WaitingRun
from tests.agent.fakes import FakeGitHub, make_run
from tests.factories import (
    GitHubInstallationFactory,
    InvestigationFactory,
    OrganizationMemberFactory,
    RepositoryFactory,
    UserFactory,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []
    monkeypatch.setattr(agent_tasks.run_investigation, "delay", calls.append)
    return calls


@pytest.fixture
def repo() -> Any:
    inst = GitHubInstallationFactory(installation_id=77)
    return RepositoryFactory(installation=inst, full_name="acme/shop")


def _use_up_the_limit(repo: Any, n: int = 2) -> None:
    for i in range(n):
        InvestigationFactory(repository=repo, workflow_run_id=1000 + i, status="completed")


def _github(run_id: int = 9) -> FakeGitHub:
    return FakeGitHub(
        recent_failed_runs=[run_id],
        run=make_run(id=run_id, name="CI", head_branch="ft/s9-1", head_sha="b" * 40),
    )


@override_settings(BUILDFIX_MAX_RUNS_PER_ORG_PER_DAY=2)
def test_a_webhook_run_over_the_daily_limit_waits(
    repo: Any, queued: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_up_the_limit(repo)
    monkeypatch.setattr(agent_tasks, "get_github_client", lambda: _github())
    outcome = agent_tasks.start_from_webhook(repo.pk, 9)
    assert outcome["outcome"].startswith("waiting")
    waiting = WaitingRun.objects.get()
    assert (waiting.repository, waiting.workflow_run_id) == (repo, 9)
    assert (waiting.branch, waiting.workflow_name, waiting.commit_sha) == (
        "ft/s9-1",
        "CI",
        "b" * 40,
    )
    assert "Daily limit reached" in waiting.reason
    assert Investigation.objects.filter(workflow_run_id=9).count() == 0
    assert queued == []


@override_settings(BUILDFIX_MAX_RUNS_PER_ORG_PER_DAY=2)
def test_a_polled_run_over_the_daily_limit_waits_once(repo: Any, queued: list[int]) -> None:
    _use_up_the_limit(repo)
    poll_missed_failures(_github())
    poll_missed_failures(_github())  # seen again 5 minutes later: still one row
    assert WaitingRun.objects.count() == 1


def test_other_refusals_do_not_wait(repo: Any, queued: list[int]) -> None:
    InvestigationFactory(repository=repo, workflow_run_id=500, status="analyzing")  # busy repo
    poll_missed_failures(_github())
    assert not WaitingRun.objects.exists()


@override_settings(BUILDFIX_MAX_RUNS_PER_ORG_PER_DAY=2)
def test_a_waiting_run_starts_once_the_window_has_room(
    repo: Any, queued: list[int], django_capture_on_commit_callbacks: Any
) -> None:
    _use_up_the_limit(repo)
    poll_missed_failures(_github())
    assert start_waiting_runs(_github()) == 0  # still no room
    assert WaitingRun.objects.count() == 1
    Investigation.objects.filter(workflow_run_id__gte=1000).update(
        created_at=timezone.now() - timedelta(hours=25)
    )
    with django_capture_on_commit_callbacks(execute=True):
        assert start_waiting_runs(_github()) == 1
    inv = Investigation.objects.get(workflow_run_id=9)
    assert queued == [inv.pk]
    assert not WaitingRun.objects.exists()


def test_a_waiting_run_that_was_started_another_way_is_cleared(
    repo: Any, queued: list[int]
) -> None:
    WaitingRun.objects.create(repository=repo, workflow_run_id=9, reason="Daily limit reached")
    InvestigationFactory(repository=repo, workflow_run_id=9, status="completed")
    start_waiting_runs(_github())
    assert not WaitingRun.objects.exists()


def test_a_waiting_run_that_no_longer_qualifies_is_cleared(repo: Any, queued: list[int]) -> None:
    WaitingRun.objects.create(repository=repo, workflow_run_id=9, reason="Daily limit reached")
    github = FakeGitHub(run=make_run(id=9, is_from_fork=True))
    assert start_waiting_runs(github) == 0
    assert not WaitingRun.objects.exists()


def test_old_waiting_runs_are_dropped(repo: Any, queued: list[int]) -> None:
    row = WaitingRun.objects.create(repository=repo, workflow_run_id=9, reason="Daily limit")
    WaitingRun.objects.filter(pk=row.pk).update(created_at=timezone.now() - timedelta(days=8))
    start_waiting_runs(_github())
    assert not WaitingRun.objects.exists()


@override_settings(BUILDFIX_INTAKE_PAUSED=True)
def test_nothing_starts_while_paused(repo: Any, queued: list[int]) -> None:
    WaitingRun.objects.create(repository=repo, workflow_run_id=9, reason="Daily limit reached")
    assert start_waiting_runs(_github()) == 0
    assert WaitingRun.objects.count() == 1


def test_the_dashboard_lists_waiting_runs_of_my_organizations_only(repo: Any) -> None:
    user = UserFactory()
    OrganizationMemberFactory(user=user, organization=repo.organization)
    WaitingRun.objects.create(
        repository=repo,
        workflow_run_id=9,
        branch="ft/s9-1",
        workflow_name="CI",
        reason="Daily limit reached: 2 investigation runs per organization in 24 hours.",
    )
    WaitingRun.objects.create(repository=RepositoryFactory(), workflow_run_id=10, reason="x")
    client = APIClient()
    client.force_authenticate(user)
    body = client.get("/api/dashboard/").json()
    assert [(w["repository"], w["workflow_run_id"], w["branch"]) for w in body["waiting_runs"]] == [
        ("acme/shop", 9, "ft/s9-1")
    ]
    assert body["waiting_runs"][0]["reason"].startswith("Daily limit reached")
