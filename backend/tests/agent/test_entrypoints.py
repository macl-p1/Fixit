"""Service, Celery task and management command (PLAN Phase 2 entry points)."""

from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from django.core.management import CommandError, call_command
from django.test import override_settings

from apps.agent_service import services, tasks
from apps.agent_service.llm.fake import FakeLLMClient
from apps.agent_service.runner import AgentDeps
from apps.agent_service.services import InvestigationRejected, start_investigation
from apps.github_integration.client import InstallationInfo
from apps.github_integration.models import GitHubInstallation
from apps.investigations.models import Investigation
from apps.investigations.models import InvestigationStatus as S
from apps.repositories.models import Repository
from tests.agent.fakes import FakeGitHub, make_run
from tests.agent.helpers import SHOP_REPO, make_tarball
from tests.agent.test_workflow import ANALYSIS, CONTEXT_STEP, GOOD, LOG, ROOT
from tests.factories import GitHubInstallationFactory, OrganizationFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub(logs={2: LOG}, tarball=make_tarball(SHOP_REPO))


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    sent: list[int] = []
    monkeypatch.setattr(tasks.run_investigation, "delay", lambda pk: sent.append(pk))
    return sent


def test_start_investigation_creates_records_and_queues(
    github: FakeGitHub, queued: list[int], django_capture_on_commit_callbacks: Any
) -> None:
    org = OrganizationFactory()
    with django_capture_on_commit_callbacks(execute=True):
        inv = start_investigation(organization=org, full_name="acme/shop", run_id=9, github=github)
    assert inv.status == S.PENDING
    assert (inv.workflow_run_id, inv.workflow_name, inv.branch) == (9, "CI", "main")
    assert inv.commit_sha == "a" * 40
    repo = Repository.objects.get()
    assert (repo.full_name, repo.github_repository_id, repo.organization) == ("acme/shop", 1, org)
    assert GitHubInstallation.objects.get().installation_id == 77
    assert queued == [inv.pk]


def test_same_run_twice_gives_the_same_investigation(
    github: FakeGitHub, queued: list[int], django_capture_on_commit_callbacks: Any
) -> None:
    org = OrganizationFactory()
    with django_capture_on_commit_callbacks(execute=True):
        first = start_investigation(
            organization=org, full_name="acme/shop", run_id=9, github=github
        )
        second = start_investigation(
            organization=org, full_name="acme/shop", run_id=9, github=github
        )
    assert first.pk == second.pk
    assert Investigation.objects.count() == 1


@pytest.mark.parametrize(
    ("run", "message"),
    [
        (make_run(conclusion="success"), "did not fail"),
        (make_run(status="in_progress", conclusion=None), "did not fail"),
        (make_run(is_from_fork=True), "fork"),
        (make_run(head_branch="buildfix/12-abc1234"), "BuildFix's own branch"),
    ],
)
def test_runs_that_must_not_be_investigated(
    github: FakeGitHub, queued: list[int], run: Any, message: str
) -> None:
    github.run = run
    with pytest.raises(InvestigationRejected, match=message):
        start_investigation(
            organization=OrganizationFactory(), full_name="acme/shop", run_id=9, github=github
        )
    assert not Investigation.objects.exists()
    assert queued == []


def test_installation_owned_by_another_org_is_refused(
    github: FakeGitHub, queued: list[int]
) -> None:
    GitHubInstallationFactory(installation_id=77)  # linked to some other organization
    with pytest.raises(InvestigationRejected, match="another organization"):
        start_investigation(
            organization=OrganizationFactory(), full_name="acme/shop", run_id=9, github=github
        )


@override_settings(AGENT_CHECKPOINTER="memory")
def test_celery_task_runs_the_agent(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    org = OrganizationFactory()
    inv = start_investigation(organization=org, full_name="acme/shop", run_id=9, github=github)
    llm = FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD])
    monkeypatch.setattr(
        services, "default_deps", lambda key=None: AgentDeps(llm=llm, github=github)
    )
    with override_settings(AGENT_WORKSPACE_DIR=str(tmp_path)):
        result = tasks.run_investigation.delay(inv.pk).get()
    inv.refresh_from_db()
    assert inv.status == S.VALIDATING
    assert result["status"] == "validating"


def test_task_marks_failed_when_setup_is_broken(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    inv = start_investigation(
        organization=OrganizationFactory(), full_name="acme/shop", run_id=9, github=github
    )

    def broken(key: object = None) -> AgentDeps:
        from django.core.exceptions import ImproperlyConfigured

        raise ImproperlyConfigured("Set OPENAI_API_KEY to run the agent")

    monkeypatch.setattr(services, "default_deps", broken)
    tasks.run_investigation.delay(inv.pk).get()
    inv.refresh_from_db()
    assert inv.status == S.FAILED
    assert "OPENAI_API_KEY" in inv.status_reason


def test_task_skips_concurrent_duplicate(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from django.core.cache import cache

    inv = start_investigation(
        organization=OrganizationFactory(), full_name="acme/shop", run_id=9, github=github
    )
    cache.add(tasks.lock_key(inv.pk), "other-worker", 60)
    monkeypatch.setattr(services, "default_deps", lambda key=None: pytest.fail("must not run"))
    assert tasks.run_investigation.delay(inv.pk).get() == {
        "skipped": True,
        "reason": "already running",
    }


def test_management_command(
    github: FakeGitHub,
    queued: list[int],
    monkeypatch: pytest.MonkeyPatch,
    django_capture_on_commit_callbacks: Any,
) -> None:
    org = OrganizationFactory()
    monkeypatch.setattr(
        "apps.agent_service.management.commands.investigate_run.get_github_client", lambda: github
    )
    out = StringIO()
    with django_capture_on_commit_callbacks(execute=True):
        call_command(
            "investigate_run",
            "--repo",
            "acme/shop",
            "--run-id",
            "9",
            "--org",
            str(org.pk),
            stdout=out,
        )
    inv = Investigation.objects.get()
    assert f"Investigation {inv.pk}" in out.getvalue()
    assert queued == [inv.pk]


def test_management_command_errors(
    github: FakeGitHub, queued: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "apps.agent_service.management.commands.investigate_run.get_github_client", lambda: github
    )
    with pytest.raises(CommandError, match="organization"):
        call_command("investigate_run", "--repo", "acme/shop", "--run-id", "9", "--org", "999")
    github.run = make_run(conclusion="success")
    org = OrganizationFactory()
    with pytest.raises(CommandError, match="did not fail"):
        call_command(
            "investigate_run", "--repo", "acme/shop", "--run-id", "9", "--org", str(org.pk)
        )


def test_installation_lookup_uses_existing_link(github: FakeGitHub, queued: list[int]) -> None:
    org = OrganizationFactory()
    GitHubInstallationFactory(organization=org, installation_id=77)
    github.installation = InstallationInfo(77, "acme", "Organization")
    start_investigation(organization=org, full_name="acme/shop", run_id=9, github=github)
    assert GitHubInstallation.objects.count() == 1


@override_settings(AGENT_CHECKPOINTER="memory")
def test_management_command_sync_runs_once_without_queueing(
    github: FakeGitHub,
    queued: list[int],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    django_capture_on_commit_callbacks: Any,
) -> None:
    org = OrganizationFactory()
    llm = FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD])
    monkeypatch.setattr(
        "apps.agent_service.management.commands.investigate_run.get_github_client", lambda: github
    )
    monkeypatch.setattr(
        services, "default_deps", lambda key=None: AgentDeps(llm=llm, github=github)
    )
    out = StringIO()
    with (
        override_settings(AGENT_WORKSPACE_DIR=str(tmp_path)),
        django_capture_on_commit_callbacks(execute=True),
    ):
        call_command(
            "investigate_run",
            "--repo",
            "acme/shop",
            "--run-id",
            "9",
            "--org",
            str(org.pk),
            "--sync",
            stdout=out,
        )
    assert queued == []
    assert "Finished: validating" in out.getvalue()
    assert Investigation.objects.get().status == S.VALIDATING


def test_one_agent_run_per_organization_at_a_time(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """audit_2 L1: while one of an organization's runs holds an agent worker, its other runs
    wait (re-queued) instead of taking the remaining workers from other organizations."""
    from django.core.cache import cache

    inv = start_investigation(
        organization=OrganizationFactory(), full_name="acme/shop", run_id=9, github=github
    )
    org_id = inv.repository.organization_id
    cache.add(tasks.org_lock_key(org_id), "another-investigation", 60)
    requeued: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        tasks.run_investigation, "apply_async", lambda *a, **k: requeued.append((a, k))
    )
    monkeypatch.setattr(services, "default_deps", lambda key=None: pytest.fail("must not run"))
    assert tasks.run_investigation(inv.pk) == {"skipped": True, "reason": "organization busy"}
    assert requeued == [(((inv.pk,),), {"countdown": 60})]
    assert cache.get(tasks.lock_key(inv.pk)) is None  # its own lock was released
    cache.delete(tasks.org_lock_key(org_id))


@override_settings(BUILDFIX_ONE_AGENT_RUN_PER_ORG=False)
def test_the_per_organization_limit_can_be_turned_off(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from django.core.cache import cache

    inv = start_investigation(
        organization=OrganizationFactory(), full_name="acme/shop", run_id=9, github=github
    )
    cache.add(tasks.org_lock_key(inv.repository.organization_id), "another", 60)
    ran: list[int] = []
    monkeypatch.setattr(services, "execute_investigation", lambda pk: (ran.append(pk), {})[1])
    tasks.run_investigation(inv.pk)
    assert ran == [inv.pk]
    cache.delete(tasks.org_lock_key(inv.repository.organization_id))
