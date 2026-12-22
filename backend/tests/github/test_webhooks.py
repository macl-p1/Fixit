"""POST /api/webhooks/github/ (SPEC §9, PLAN Phase 4)."""

import hashlib
import hmac
import json
from collections.abc import Callable
from typing import Any

import pytest
from rest_framework.test import APIClient

from apps.agent_service import tasks
from apps.github_integration.models import WebhookDelivery
from apps.investigations.models import Investigation
from apps.repositories.models import Repository
from tests.agent.fakes import FakeGitHub, make_run
from tests.factories import GitHubInstallationFactory, RepositoryFactory

pytestmark = pytest.mark.django_db
URL = "/api/webhooks/github/"
SECRET = "test-webhook-secret"


def sign(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def post(
    payload: Any,
    *,
    event: str = "workflow_run",
    delivery: str = "d-1",
    signature: str | None = None,
    raw: bytes | None = None,
) -> Any:
    body = raw if raw is not None else json.dumps(payload).encode()
    headers = {"HTTP_X_GITHUB_EVENT": event}
    if delivery:
        headers["HTTP_X_GITHUB_DELIVERY"] = delivery
    headers["HTTP_X_HUB_SIGNATURE_256"] = sign(body) if signature is None else signature
    return APIClient().post(URL, data=body, content_type="application/json", **headers)


@pytest.fixture
def repo() -> Repository:
    return RepositoryFactory(github_repository_id=555, full_name="acme/shop")


def run_payload(repo: Repository, **run: Any) -> dict[str, Any]:
    workflow_run = {
        "id": 9,
        "name": "CI",
        "head_branch": "main",
        "head_sha": "a" * 40,
        "status": "completed",
        "conclusion": "failure",
        "head_repository": {"id": repo.github_repository_id},
        "actor": {"login": "dev"},
        "triggering_actor": {"login": "dev"},
    }
    workflow_run.update(run)
    return {
        "action": "completed",
        "workflow_run": workflow_run,
        "repository": {"id": repo.github_repository_id, "full_name": repo.full_name},
        "installation": {"id": repo.installation.installation_id},
    }


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(tasks.start_from_webhook, "delay", lambda r, run: sent.append((r, run)))
    return sent


@pytest.fixture
def on_commit(django_capture_on_commit_callbacks: Any) -> Callable[..., Any]:
    def call(*args: Any, **kwargs: Any) -> Any:
        with django_capture_on_commit_callbacks(execute=True):
            return post(*args, **kwargs)

    return call


# -- signature and request checks ---------------------------------------------------------------


@pytest.mark.parametrize(
    "signature", ["", "sha256=" + "0" * 64, "sha1=abc", sign(b"other body"), sign(b"{}", "wrong")]
)
def test_bad_signatures_are_rejected(repo: Repository, signature: str) -> None:
    response = post(run_payload(repo), signature=signature)
    assert response.status_code == 401
    assert not WebhookDelivery.objects.exists()


def test_missing_secret_configuration_is_503(repo: Repository, settings: Any) -> None:
    settings.GITHUB_WEBHOOK_SECRET = ""
    assert post(run_payload(repo)).status_code == 503


def test_invalid_json_and_missing_delivery_are_400(repo: Repository) -> None:
    assert post(None, raw=b"{not json").status_code == 400
    assert post(run_payload(repo), delivery="").status_code == 400


def test_oversized_payload_is_413(repo: Repository, settings: Any) -> None:
    settings.WEBHOOK_MAX_BYTES = 100
    assert post({"pad": "x" * 500}).status_code == 413


def test_ping(repo: Repository) -> None:
    response = post({"zen": "hi"}, event="ping")
    assert response.status_code == 200
    assert WebhookDelivery.objects.get().outcome == "pong"


# -- workflow_run ---------------------------------------------------------------------------------


def test_failed_run_on_connected_repo_is_queued(
    repo: Repository, queued: list[tuple[int, int]], on_commit: Callable[..., Any]
) -> None:
    response = on_commit(run_payload(repo))
    assert response.status_code == 202
    assert queued == [(repo.pk, 9)]
    delivery = WebhookDelivery.objects.get()
    assert (delivery.delivery_id, delivery.event, delivery.action, delivery.outcome) == (
        "d-1",
        "workflow_run",
        "completed",
        "queued",
    )


def test_redelivered_webhook_does_nothing(
    repo: Repository, queued: list[tuple[int, int]], on_commit: Callable[..., Any]
) -> None:
    assert on_commit(run_payload(repo)).status_code == 202
    again = on_commit(run_payload(repo))
    assert again.status_code == 200 and again.json()["detail"] == "duplicate delivery"
    assert queued == [(repo.pk, 9)]


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"conclusion": "success"}, "did not fail"),
        ({"conclusion": "cancelled"}, "did not fail"),
        ({"head_branch": "buildfix/12-abcdef0"}, "buildfix branch"),
        ({"head_repository": {"id": 1}}, "fork"),
        ({"triggering_actor": {"login": "buildfix-test[bot]"}}, "bot"),
    ],
)
def test_runs_that_must_not_be_investigated_are_ignored(
    repo: Repository,
    queued: list[tuple[int, int]],
    on_commit: Callable[..., Any],
    changes: dict[str, Any],
    reason: str,
) -> None:
    response = on_commit(run_payload(repo, **changes))
    assert response.status_code == 200
    assert queued == []
    assert reason in WebhookDelivery.objects.get().outcome


def test_non_completed_actions_are_ignored(repo: Repository, queued: list[Any]) -> None:
    payload = run_payload(repo) | {"action": "requested"}
    assert post(payload).status_code == 200
    assert queued == []


def test_unknown_or_disconnected_repositories_are_ignored(
    repo: Repository, queued: list[Any], on_commit: Callable[..., Any]
) -> None:
    payload = run_payload(repo)
    payload["repository"]["id"] = 4040
    assert on_commit(payload, delivery="d-a").status_code == 200
    repo.is_active = False
    repo.save()
    assert on_commit(run_payload(repo), delivery="d-b").status_code == 200
    assert queued == []


def test_installation_mismatch_is_ignored(
    repo: Repository, queued: list[Any], on_commit: Callable[..., Any]
) -> None:
    payload = run_payload(repo)
    payload["installation"]["id"] = 123456
    assert on_commit(payload).status_code == 200
    assert queued == []


# -- installation events --------------------------------------------------------------------------


def test_installation_suspend_unsuspend_and_delete(repo: Repository) -> None:
    inst = repo.installation
    body = {"installation": {"id": inst.installation_id}}
    post(body | {"action": "suspend"}, event="installation", delivery="i-1")
    inst.refresh_from_db()
    assert inst.suspended_at is not None
    post(body | {"action": "unsuspend"}, event="installation", delivery="i-2")
    inst.refresh_from_db()
    assert inst.suspended_at is None
    post(body | {"action": "deleted"}, event="installation", delivery="i-3")
    inst.refresh_from_db()
    repo.refresh_from_db()
    assert inst.suspended_at is not None and repo.is_active is False


def test_repositories_removed_from_installation_are_disconnected(repo: Repository) -> None:
    other = RepositoryFactory(installation=GitHubInstallationFactory(), github_repository_id=777)
    payload = {
        "action": "removed",
        "installation": {"id": repo.installation.installation_id},
        "repositories_removed": [{"id": 555}, {"id": 777}],
    }
    assert post(payload, event="installation_repositories").status_code == 200
    repo.refresh_from_db()
    other.refresh_from_db()
    assert repo.is_active is False
    assert other.is_active is True  # belongs to a different installation


def test_unknown_events_are_recorded_and_ignored(repo: Repository) -> None:
    assert post({"action": "opened"}, event="issues").status_code == 200
    assert WebhookDelivery.objects.get().outcome.startswith("ignored")


# -- the queued task -------------------------------------------------------------------------------


def test_start_from_webhook_creates_one_investigation(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeGitHub(run=make_run(id=9))
    monkeypatch.setattr(tasks, "get_github_client", lambda: fake)
    monkeypatch.setattr(tasks.run_investigation, "delay", lambda pk: None)
    tasks.start_from_webhook(repo.pk, 9)
    tasks.start_from_webhook(repo.pk, 9)
    inv = Investigation.objects.get()
    assert (inv.repository, inv.workflow_run_id, inv.commit_sha) == (repo, 9, "a" * 40)


def test_start_from_webhook_rechecks_guards(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeGitHub(run=make_run(id=9, actor_login="buildfix-test[bot]"))
    monkeypatch.setattr(tasks, "get_github_client", lambda: fake)
    assert tasks.start_from_webhook(repo.pk, 9)["outcome"].startswith("rejected")
    assert not Investigation.objects.exists()


def test_start_from_webhook_skips_disconnected_repos(repo: Repository) -> None:
    repo.is_active = False
    repo.save()
    assert tasks.start_from_webhook(repo.pk, 9)["outcome"] == "repository not connected"


def test_an_error_inside_handling_is_not_mistaken_for_a_duplicate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """audit_1 L5: a database conflict while handling the event returns 500 and records
    nothing, so GitHub's redelivery is processed instead of being dropped as a duplicate."""
    from django.db import IntegrityError

    from apps.github_integration import webhooks

    calls: list[str] = []

    def failing(event: str, payload: Any) -> tuple[str, bool]:
        calls.append(event)
        if len(calls) == 1:
            raise IntegrityError("unique constraint failed elsewhere")
        return "pong", False

    monkeypatch.setattr(webhooks, "handle", failing)
    body = json.dumps({"zen": "x"}).encode()
    headers = {
        "HTTP_X_GITHUB_EVENT": "ping",
        "HTTP_X_GITHUB_DELIVERY": "d-err",
        "HTTP_X_HUB_SIGNATURE_256": sign(body),
    }
    client = APIClient(raise_request_exception=False)
    first = client.post(URL, data=body, content_type="application/json", **headers)
    assert first.status_code == 500
    assert not WebhookDelivery.objects.filter(delivery_id="d-err").exists()
    again = client.post(URL, data=body, content_type="application/json", **headers)
    assert again.status_code == 200 and again.json()["detail"] == "pong"
    assert WebhookDelivery.objects.get(delivery_id="d-err").outcome == "pong"
