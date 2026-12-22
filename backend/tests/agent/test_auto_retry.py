"""Automatic retries after transient errors (owner's decision, 2026-12-22): a run that ends
`failed` because of an error that can go away on its own is started again, up to
BUILDFIX_AUTO_RETRIES times, through the same intake gate as a manual retry. `unable_to_fix`
and permanent errors are final."""

from pathlib import Path
from typing import Any

import httpx
import openai
import pytest
from django.test import override_settings
from rest_framework.test import APIClient

from apps.agent_service import tasks as agent_tasks
from apps.agent_service.llm.base import LLMError, LLMIncomplete, LLMOutputLimit, LLMRefusal
from apps.agent_service.llm.fake import FakeLLMClient
from apps.agent_service.pull_requests import PullRequestError
from apps.agent_service.retry_policy import is_transient
from apps.agent_service.runner import AgentDeps, run_agent
from apps.agent_service.services import schedule_auto_retry
from apps.github_integration.client import GitHubError, GitHubNotFound
from apps.investigations.models import Investigation
from apps.investigations.models import InvestigationStatus as S
from apps.investigations.status import transition
from tests.agent.fakes import FakeGitHub
from tests.agent.test_workflow import LOG
from tests.factories import GitHubInstallationFactory, InvestigationFactory, RepositoryFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """(investigation id, countdown) of every automatically scheduled run."""
    calls: list[tuple[int, int]] = []

    def apply_async(args: tuple[int], countdown: int = 0, **_: Any) -> None:
        calls.append((args[0], countdown))

    monkeypatch.setattr(agent_tasks.run_investigation, "apply_async", apply_async)
    monkeypatch.setattr(agent_tasks.run_investigation, "delay", lambda pk: calls.append((pk, 0)))
    return calls


@pytest.fixture
def investigation() -> Investigation:
    inst = GitHubInstallationFactory(installation_id=77)
    repo = RepositoryFactory(installation=inst, full_name="acme/shop")
    return InvestigationFactory(repository=repo, workflow_run_id=9, commit_sha="a" * 40)


@pytest.fixture(autouse=True)
def _settings(tmp_path: Path) -> Any:
    with override_settings(
        AGENT_CHECKPOINTER="memory",
        AGENT_WORKSPACE_DIR=str(tmp_path),
        BUILDFIX_AUTO_RETRIES=3,
    ):
        yield


def _api_error(status: int, code: str = "") -> openai.APIStatusError:
    request = httpx.Request("POST", "https://api.openai.com/v1/responses")
    response = httpx.Response(status, request=request)
    return openai.APIStatusError("x", response=response, body={"code": code})


def _llm_error(cause: BaseException | None, message: str = "x") -> LLMError:
    try:
        try:
            raise cause if cause is not None else RuntimeError()
        except BaseException as inner:
            if cause is None:
                raise LLMError(message) from None
            raise LLMError(message) from inner
    except LLMError as exc:
        return exc


# -- which errors are transient ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc",
    [
        GitHubError("GitHub API error 502 while x", 502),
        GitHubError("GitHub API error 429 while x", 429),
        GitHubError("network down"),  # no status: connection problem
        _llm_error(_api_error(500)),
        _llm_error(_api_error(503)),
        _llm_error(_api_error(429, "rate_limit_exceeded")),
        _llm_error(openai.APIConnectionError(request=httpx.Request("GET", "https://x"))),
        _llm_error(ValueError("bad json"), "could not parse model output: ValueError"),
        LLMIncomplete("model did not produce an answer within the tool-call budget"),
        TimeoutError(),
        ConnectionError(),
        httpx.ReadTimeout("slow"),
    ],
)
def test_transient_errors(exc: BaseException) -> None:
    assert is_transient(exc)


@pytest.mark.parametrize(
    "exc",
    [
        GitHubNotFound("GitHub API error 404 while x", 404),
        GitHubError("GitHub API error 403 while x", 403),
        GitHubError("GitHub API error 422 while x", 422),
        PullRequestError("The GitHub App lacks write permission on this repository", 403),
        PullRequestError("Branch buildfix/1-a already exists with different content"),
        _llm_error(None, "OpenAI rejected your key (401). Update or remove it in Settings."),
        _llm_error(_api_error(400)),
        _llm_error(_api_error(429, "insufficient_quota")),
        LLMRefusal("declined"),
        LLMOutputLimit("response incomplete: max_output_tokens"),  # same request, same end
        KeyError("bug"),
        TypeError("bug"),
    ],
)
def test_permanent_errors(exc: BaseException) -> None:
    assert not is_transient(exc)


# -- scheduling ---------------------------------------------------------------------------------------


def _failed(inv: Investigation, reason: str = "x failed") -> Investigation:
    transition(inv, S.FETCHING_LOGS)
    transition(inv, S.FAILED, reason=reason)
    inv.refresh_from_db()
    return inv


def test_schedule_restarts_a_failed_run_with_backoff(
    investigation: Investigation,
    queued: list[tuple[int, int]],
    django_capture_on_commit_callbacks: Any,
) -> None:
    inv = _failed(investigation, "fetch_logs failed: GitHub API error 502")
    with django_capture_on_commit_callbacks(execute=True):
        assert schedule_auto_retry(inv.pk, "fetch_logs failed: GitHub API error 502")
    inv.refresh_from_db()
    assert inv.status == S.PENDING and inv.auto_retries == 1 and inv.run_number == 2
    assert inv.status_reason.startswith("Automatic retry 1 of 3")
    assert queued == [(inv.pk, 30)]


def test_backoff_grows_and_stops_at_the_limit(
    investigation: Investigation,
    queued: list[tuple[int, int]],
    django_capture_on_commit_callbacks: Any,
) -> None:
    inv = investigation
    for n in (1, 2, 3):
        inv = _failed(inv)
        with django_capture_on_commit_callbacks(execute=True):
            assert schedule_auto_retry(inv.pk, "boom")
        inv.refresh_from_db()
        assert inv.auto_retries == n
    inv = _failed(inv)
    with django_capture_on_commit_callbacks(execute=True):
        assert not schedule_auto_retry(inv.pk, "boom")
    inv.refresh_from_db()
    assert inv.status == S.FAILED
    assert [c for _, c in queued] == [30, 60, 120]


def test_paused_intake_or_finished_runs_are_not_retried(
    investigation: Investigation, queued: list[tuple[int, int]]
) -> None:
    inv = _failed(investigation)
    with override_settings(BUILDFIX_INTAKE_PAUSED=True):
        assert not schedule_auto_retry(inv.pk, "boom")
    inv.refresh_from_db()
    assert inv.status == S.FAILED and inv.auto_retries == 0
    done = InvestigationFactory(status=S.UNABLE_TO_FIX)
    assert not schedule_auto_retry(done.pk, "boom")
    assert queued == []


def test_zero_disables_automatic_retries(
    investigation: Investigation, queued: list[tuple[int, int]]
) -> None:
    inv = _failed(investigation)
    with override_settings(BUILDFIX_AUTO_RETRIES=0):
        assert not schedule_auto_retry(inv.pk, "boom")
    assert queued == []


# -- end to end through the agent ---------------------------------------------------------------------


class FlakyGitHub(FakeGitHub):
    def __init__(self, error: Exception, **kw: Any) -> None:
        super().__init__(**kw)
        self.error = error

    def get_workflow_run(self, installation_id: int, full_name: str, run_id: int) -> Any:
        raise self.error


def _run(inv: Investigation, github: FakeGitHub) -> None:
    run_agent(inv.pk, deps=AgentDeps(llm=FakeLLMClient([]), github=github))


def test_a_transient_crash_in_a_step_is_retried(
    investigation: Investigation,
    queued: list[tuple[int, int]],
    django_capture_on_commit_callbacks: Any,
) -> None:
    github = FlakyGitHub(GitHubError("GitHub API error 502 while x", 502), logs={2: LOG})
    with django_capture_on_commit_callbacks(execute=True):
        _run(investigation, github)
    investigation.refresh_from_db()
    assert investigation.status == S.PENDING
    assert investigation.auto_retries == 1
    assert queued == [(investigation.pk, 30)]


def test_a_permanent_crash_stays_failed(
    investigation: Investigation,
    queued: list[tuple[int, int]],
    django_capture_on_commit_callbacks: Any,
) -> None:
    github = FlakyGitHub(GitHubNotFound("GitHub API error 404 while x", 404), logs={2: LOG})
    with django_capture_on_commit_callbacks(execute=True):
        _run(investigation, github)
    investigation.refresh_from_db()
    assert investigation.status == S.FAILED
    assert investigation.auto_retries == 0
    assert queued == []


def test_the_stuck_run_reaper_retries(
    investigation: Investigation,
    queued: list[tuple[int, int]],
    django_capture_on_commit_callbacks: Any,
) -> None:
    from datetime import timedelta

    from django.utils import timezone

    transition(investigation, S.FETCHING_LOGS)
    Investigation.objects.filter(pk=investigation.pk).update(
        created_at=timezone.now() - timedelta(hours=3)
    )
    investigation.status_changes.update(created_at=timezone.now() - timedelta(hours=3))
    with django_capture_on_commit_callbacks(execute=True):
        assert agent_tasks.reap_stuck_investigations() == 1
    investigation.refresh_from_db()
    assert investigation.status == S.PENDING and investigation.auto_retries == 1


def test_a_manual_retry_resets_the_automatic_count(
    investigation: Investigation, queued: list[tuple[int, int]]
) -> None:
    inv = _failed(investigation)
    Investigation.objects.filter(pk=inv.pk).update(auto_retries=3)
    owner = inv.repository.organization.owner
    api = APIClient()
    api.force_authenticate(owner)
    assert api.post(f"/api/investigations/{inv.pk}/retry/").status_code == 202
    inv.refresh_from_db()
    assert inv.auto_retries == 0
