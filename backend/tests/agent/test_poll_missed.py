"""Item 5 (2026-12-22): failures whose webhook never arrived are picked up by polling GitHub.
Each found run goes through the same start path and checks as a webhook (forks, bot runs and
BuildFix's own branches skipped; intake gate), and a run that already has an investigation is
never started twice."""

from datetime import timedelta
from typing import Any

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.agent_service import tasks as agent_tasks
from apps.agent_service.services import poll_missed_failures
from apps.investigations.models import Investigation
from tests.agent.fakes import FakeGitHub, make_run
from tests.factories import GitHubInstallationFactory, RepositoryFactory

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


def test_a_missed_failure_is_started_once(
    repo: Any, queued: list[int], django_capture_on_commit_callbacks: Any
) -> None:
    github = FakeGitHub(recent_failed_runs=[9])
    with django_capture_on_commit_callbacks(execute=True):
        assert poll_missed_failures(github) == 1
    inv = Investigation.objects.get()
    assert (inv.repository, inv.workflow_run_id) == (repo, 9)
    assert queued == [inv.pk]
    with django_capture_on_commit_callbacks(execute=True):
        assert poll_missed_failures(github) == 0  # already investigated
    assert Investigation.objects.count() == 1


def test_the_lookback_window_is_passed_to_github(repo: Any, queued: list[int]) -> None:
    github = FakeGitHub(recent_failed_runs=[])
    before = timezone.now()
    with override_settings(BUILDFIX_MISSED_RUN_LOOKBACK_MINUTES=45):
        poll_missed_failures(github)
    since = github.failed_runs_since[0]
    assert before - timedelta(minutes=46) < since < before - timedelta(minutes=44)


def test_fork_runs_and_paused_intake_start_nothing(repo: Any, queued: list[int]) -> None:
    fork = FakeGitHub(recent_failed_runs=[9], run=make_run(is_from_fork=True))
    assert poll_missed_failures(fork) == 0
    with override_settings(BUILDFIX_INTAKE_PAUSED=True):
        assert poll_missed_failures(FakeGitHub(recent_failed_runs=[9])) == 0
    assert not Investigation.objects.exists()


def test_inactive_repositories_and_suspended_installations_are_skipped(queued: list[int]) -> None:
    inst = GitHubInstallationFactory(installation_id=77, suspended_at=timezone.now())
    RepositoryFactory(installation=inst, full_name="acme/shop")
    RepositoryFactory(full_name="acme/gone", is_active=False)
    github = FakeGitHub(recent_failed_runs=[9])
    assert poll_missed_failures(github) == 0
    assert github.failed_runs_since == []  # GitHub wasn't even asked


def test_a_github_error_on_one_repository_does_not_stop_the_others(
    repo: Any, queued: list[int]
) -> None:
    from apps.github_integration.client import GitHubError

    github = FakeGitHub(recent_failed_runs=[9])
    github.list_error = GitHubError("GitHub API error 502", 502)
    assert poll_missed_failures(github) == 0  # logged, not raised


@override_settings(BUILDFIX_POLL_MISSED_RUNS=False)
def test_the_task_can_be_turned_off(repo: Any, queued: list[int]) -> None:
    assert agent_tasks.poll_missed_failures_task() == 0


@override_settings(GITHUB_APP_SLUG="buildfix-test")
def test_a_bot_run_rerun_by_a_person_is_not_started(repo: Any, queued: list[int]) -> None:
    """audit_2 H2: like the webhook path, either actor being the BuildFix bot refuses the run."""
    run = make_run(actor_login="dev", actor_logins=("buildfix-test[bot]", "dev"))
    assert poll_missed_failures(FakeGitHub(recent_failed_runs=[9], run=run)) == 0
    assert not Investigation.objects.exists()
