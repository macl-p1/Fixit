"""Basic REST API (SPEC §6) and tenant isolation."""

from typing import Any

import pytest
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.investigations.models import InvestigationStatus as S
from apps.investigations.status import transition
from tests.factories import (
    AgentExecutionFactory,
    GitHubInstallationFactory,
    InvestigationFactory,
    OrganizationFactory,
    OrganizationMemberFactory,
    ProposedFixFactory,
    PullRequestFactory,
    RepositoryFactory,
    UserFactory,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def world(user: User) -> dict[str, Any]:
    """`user` owns org A with data; org B belongs to someone else, with data."""
    out: dict[str, Any] = {}
    for key, owner in (("a", user), ("b", UserFactory())):
        org = OrganizationFactory(owner=owner)
        inst = GitHubInstallationFactory(organization=org)
        repo = RepositoryFactory(installation=inst)
        inv = InvestigationFactory(
            repository=repo, status=S.COMPLETED, failure_logs=f"E ImportError {key}"
        )
        fix = ProposedFixFactory(investigation=inv)
        pr = PullRequestFactory(investigation=inv, proposed_fix=fix)
        execution = AgentExecutionFactory(investigation=inv)
        out[key] = {"org": org, "repo": repo, "inv": inv, "fix": fix, "pr": pr, "exec": execution}
    return out


def ids(response: Any) -> set[int]:
    return {row["id"] for row in response.json()["results"]}


ENDPOINTS = [
    ("/api/repositories/", "repo"),
    ("/api/investigations/", "inv"),
    ("/api/pull-requests/", "pr"),
]


@pytest.mark.parametrize(("url", "key"), ENDPOINTS)
def test_lists_show_only_own_org(
    auth_api: APIClient, world: dict[str, Any], url: str, key: str
) -> None:
    response = auth_api.get(url)
    assert response.status_code == 200
    assert ids(response) == {world["a"][key].pk}


@pytest.mark.parametrize(("url", "key"), ENDPOINTS)
def test_other_orgs_objects_are_404(
    auth_api: APIClient, world: dict[str, Any], url: str, key: str
) -> None:
    assert auth_api.get(f"{url}{world['a'][key].pk}/").status_code == 200
    assert auth_api.get(f"{url}{world['b'][key].pk}/").status_code == 404


def test_investigation_logs_are_scoped(auth_api: APIClient, world: dict[str, Any]) -> None:
    own = auth_api.get(f"/api/investigations/{world['a']['inv'].pk}/logs/")
    assert own.status_code == 200
    assert own.json()["failure_logs"] == "E ImportError a"
    assert [e["id"] for e in own.json()["executions"]] == [world["a"]["exec"].pk]
    assert auth_api.get(f"/api/investigations/{world['b']['inv'].pk}/logs/").status_code == 404


@pytest.mark.parametrize(
    "url", [u for u, _ in ENDPOINTS] + ["/api/dashboard/", "/api/investigations/1/logs/"]
)
def test_everything_requires_login(api: APIClient, url: str) -> None:
    assert api.get(url).status_code == 403


def test_member_of_two_orgs_sees_both_and_can_narrow(
    user: User, world: dict[str, Any], api: APIClient
) -> None:
    OrganizationMemberFactory(organization=world["b"]["org"], user=user)
    api.force_authenticate(user)
    assert ids(api.get("/api/repositories/")) == {world["a"]["repo"].pk, world["b"]["repo"].pk}
    only_b = api.get(f"/api/repositories/?organization={world['b']['org'].pk}")
    assert ids(only_b) == {world["b"]["repo"].pk}


def test_inactive_repositories_are_hidden(auth_api: APIClient, world: dict[str, Any]) -> None:
    gone = RepositoryFactory(installation=world["a"]["repo"].installation, is_active=False)
    assert gone.pk not in ids(auth_api.get("/api/repositories/"))


def test_investigation_filters(auth_api: APIClient, world: dict[str, Any]) -> None:
    repo = world["a"]["repo"]
    failed = InvestigationFactory(repository=repo, status=S.FAILED)
    other_repo = RepositoryFactory(installation=repo.installation)
    elsewhere = InvestigationFactory(repository=other_repo)

    assert ids(auth_api.get("/api/investigations/?status=failed")) == {failed.pk}
    assert ids(auth_api.get(f"/api/investigations/?repository={other_repo.pk}")) == {elsewhere.pk}
    assert auth_api.get("/api/investigations/?repository=abc").status_code == 400
    assert auth_api.get("/api/investigations/?status=bogus").status_code == 400


def test_investigation_detail(auth_api: APIClient, world: dict[str, Any]) -> None:
    inv = InvestigationFactory(
        repository=world["a"]["repo"],
        error_type="ImportError",
        root_cause="A module import path is incorrect.",
        affected_files=["src/app.py"],
        explanation="Outdated import path.",
        confidence=0.91,
    )
    transition(inv, S.FETCHING_LOGS)
    transition(inv, S.ANALYZING)
    ProposedFixFactory(investigation=inv, attempt_number=1)

    body = auth_api.get(f"/api/investigations/{inv.pk}/").json()
    assert body["status"] == "analyzing"
    assert body["repository"] == {"id": inv.repository.pk, "full_name": inv.repository.full_name}
    assert body["run_url"] == (
        f"https://github.com/{inv.repository.full_name}/actions/runs/{inv.workflow_run_id}"
        f"/attempts/{inv.run_attempt}"
    )
    assert (body["error_type"], body["affected_files"], body["confidence"]) == (
        "ImportError",
        ["src/app.py"],
        0.91,
    )
    assert [c["to_status"] for c in body["status_history"]] == ["fetching_logs", "analyzing"]
    assert [f["attempt_number"] for f in body["fixes"]] == [1]
    assert body["pull_request"] is None


def test_completed_investigation_links_its_pr(auth_api: APIClient, world: dict[str, Any]) -> None:
    body = auth_api.get(f"/api/investigations/{world['a']['inv'].pk}/").json()
    assert body["pull_request"]["url"] == world["a"]["pr"].url


def test_list_is_paginated(auth_api: APIClient, world: dict[str, Any]) -> None:
    for _ in range(3):
        InvestigationFactory(repository=world["a"]["repo"], status="completed")
    page = auth_api.get("/api/investigations/?page_size=2").json()
    assert len(page["results"]) == 2 and page["next"]
    rest = auth_api.get(page["next"]).json()
    assert len(rest["results"]) == 2 and rest["next"] is None


def test_read_only(auth_api: APIClient, world: dict[str, Any]) -> None:
    url = f"/api/investigations/{world['a']['inv'].pk}/"
    assert auth_api.delete(url).status_code == 405
    assert auth_api.patch(url, {"status": "completed"}, format="json").status_code == 405


def test_dashboard(auth_api: APIClient, world: dict[str, Any]) -> None:
    repo = world["a"]["repo"]  # already has one completed investigation
    InvestigationFactory(repository=repo, status=S.FAILED)
    InvestigationFactory(repository=repo, status=S.UNABLE_TO_FIX)
    InvestigationFactory(repository=repo, status=S.VALIDATING)

    body = auth_api.get("/api/dashboard/").json()
    assert body["connected_repositories"] == 1
    assert body["total_investigations"] == 4
    assert body["successful_fixes"] == 1
    assert body["failed_investigations"] == 2
    assert body["in_progress"] == 1
    assert body["pull_requests_created"] == 1
    assert len(body["recent_activity"]) == 4
    assert body["by_status"]["validating"] == 1
    assert body["fixes_with_preexisting_failures"] == 0


def test_dashboard_counts_partial_fixes_separately(
    auth_api: APIClient, world: dict[str, Any]
) -> None:
    from apps.investigations.models import ValidationStatus

    repo = world["a"]["repo"]  # already has one completed investigation with a full pass
    partial = InvestigationFactory(repository=repo, status=S.COMPLETED)
    fix = ProposedFixFactory(
        investigation=partial,
        validation_status=ValidationStatus.PASSED_WITH_PREEXISTING_FAILURES,
    )
    PullRequestFactory(investigation=partial, proposed_fix=fix)

    body = auth_api.get("/api/dashboard/").json()
    assert body["successful_fixes"] == 1  # full passes only
    assert body["fixes_with_preexisting_failures"] == 1
    assert body["pull_requests_created"] == 2
    assert body["by_status"]["completed"] == 2


def test_fix_detail_exposes_the_validation_report(
    auth_api: APIClient, world: dict[str, Any]
) -> None:
    fix = world["a"]["fix"]
    fix.validation_report = {"policy_version": 1, "preexisting_failures": ["t.py::x"]}
    fix.save()
    body = auth_api.get(f"/api/investigations/{world['a']['inv'].pk}/").json()
    assert body["fixes"][0]["validation_report"]["preexisting_failures"] == ["t.py::x"]


def test_dashboard_for_new_user_is_empty(api: APIClient) -> None:
    newbie = UserFactory()
    OrganizationFactory(owner=newbie)
    api.force_authenticate(newbie)
    body = api.get("/api/dashboard/").json()
    assert body["total_investigations"] == 0 and body["recent_activity"] == []


def test_sandbox_runs_are_in_detail_and_logs(auth_api: APIClient, world: dict[str, Any]) -> None:
    from apps.sandbox_service.models import RunKind, RunStatus, SandboxRun

    inv = world["a"]["inv"]
    SandboxRun.objects.create(
        investigation=inv,
        proposed_fix=world["a"]["fix"],
        run_number=1,
        attempt_number=1,
        kind=RunKind.PATCHED,
        status=RunStatus.FINISHED,
        archive="gone.tar",
        check_command=["pytest", "-q"],
        install_commands=[],
        phase="test",
        install_ok=True,
        exit_code=0,
        output_tail="1 passed",
        junit={"tests": 1, "failures": 0, "errors": 0, "skipped": 0},
    )
    detail = auth_api.get(f"/api/investigations/{inv.pk}/").json()
    run = detail["sandbox_runs"][0]
    assert (run["kind"], run["exit_code"], run["check_command"]) == ("patched", 0, ["pytest", "-q"])
    assert "archive" not in run  # internal hand-off path is not exposed
    logs = auth_api.get(f"/api/investigations/{inv.pk}/logs/").json()
    assert logs["sandbox_runs"][0]["output_tail"] == "1 passed"
    other = world["b"]["inv"]
    assert auth_api.get(f"/api/investigations/{other.pk}/logs/").status_code == 404


def test_lists_tell_partial_fixes_from_full_passes(
    auth_api: APIClient, world: dict[str, Any]
) -> None:
    from apps.investigations.models import ValidationStatus

    repo = world["a"]["repo"]
    full = world["a"]["inv"]
    full.status = S.COMPLETED
    full.save()
    world["a"]["fix"].validation_status = ValidationStatus.PASSED
    world["a"]["fix"].save()
    partial = InvestigationFactory(repository=repo, status=S.COMPLETED)
    fix = ProposedFixFactory(
        investigation=partial,
        validation_status=ValidationStatus.PASSED_WITH_PREEXISTING_FAILURES,
    )
    PullRequestFactory(investigation=partial, proposed_fix=fix)
    running = InvestigationFactory(repository=repo, status=S.VALIDATING)
    ProposedFixFactory(investigation=running, attempt_number=1, validation_status="failed")
    ProposedFixFactory(investigation=running, attempt_number=2, validation_status="pending")

    rows = {r["id"]: r for r in auth_api.get("/api/investigations/").json()["results"]}
    assert rows[full.pk]["fix_status"] == "passed"
    assert rows[partial.pk]["fix_status"] == "passed_with_preexisting_failures"
    assert rows[running.pk]["fix_status"] == "pending"  # latest attempt of the current run

    activity = {r["id"]: r for r in auth_api.get("/api/dashboard/").json()["recent_activity"]}
    assert activity[partial.pk]["fix_status"] == "passed_with_preexisting_failures"

    detail = auth_api.get(f"/api/investigations/{partial.pk}/").json()
    assert detail["fix_status"] == "passed_with_preexisting_failures"

    repos = auth_api.get("/api/repositories/").json()["results"]
    (mine,) = [r for r in repos if r["id"] == repo.pk]
    assert mine["latest_status"] == "validating"
    assert mine["latest_fix_status"] == "passed_with_preexisting_failures"  # latest PR's fix


def test_dashboard_full_passes_plus_partial_equals_completed(
    auth_api: APIClient, world: dict[str, Any]
) -> None:
    from apps.investigations.models import ValidationStatus

    repo = world["a"]["repo"]
    for _ in range(2):
        inv = InvestigationFactory(repository=repo, status=S.COMPLETED)
        fix = ProposedFixFactory(
            investigation=inv,
            validation_status=ValidationStatus.PASSED_WITH_PREEXISTING_FAILURES,
        )
        PullRequestFactory(investigation=inv, proposed_fix=fix)
    body = auth_api.get("/api/dashboard/").json()
    assert body["fixes_with_preexisting_failures"] == 2
    assert (
        body["successful_fixes"] + body["fixes_with_preexisting_failures"]
        == (body["by_status"]["completed"])
    )
