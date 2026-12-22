"""Regression tests for the private-beta security hardening (audit 2026-12-21, P0/P1).

H1 invite-only registration and the GitHub account allowlist; H2 client IP and per-email
login lockout; H3 pause switch, daily cap and one active investigation per repository;
M2 admin off in production; L1 patch mode rules; production startup checks.
"""

import importlib
import os
import subprocess
import sys
from datetime import timedelta
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import RequestFactory, override_settings
from django.urls import clear_url_caches
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.invitations import create_invitation
from apps.accounts.models import Invitation, User
from apps.agent_service import services as agent_services
from apps.agent_service import tasks
from apps.agent_service.patching import check_patch_rules
from apps.core.client_ip import client_ip
from apps.github_integration.allowlist import account_allowed
from apps.investigations.intake import IntakeRefused, check_intake, runs_in_window, set_paused
from apps.investigations.models import Investigation, StatusChange
from apps.investigations.models import InvestigationStatus as S
from tests.agent.fakes import FakeGitHub, make_run
from tests.factories import (
    InvestigationFactory,
    OrganizationFactory,
    RepositoryFactory,
    UserFactory,
)

pytestmark = pytest.mark.django_db
BACKEND = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    from django.core.cache import cache

    cache.clear()


# -- H1: invite-only registration --------------------------------------------------------------


def register(api: APIClient, email: str, invite: str | None = None, **extra: Any) -> Any:
    data = {"email": email, "password": "a-Very-long-passphrase-42", **extra}
    if invite is not None:
        data["invite"] = invite
    return api.post("/api/auth/register/", data, format="json")


@override_settings(REGISTRATION_MODE="invite")
def test_invite_mode_refuses_registration_without_a_valid_invitation() -> None:
    api = APIClient()
    assert register(api, "new@example.com").status_code == 403
    assert register(api, "new@example.com", "made-up-token").status_code == 403
    assert not User.objects.filter(email="new@example.com").exists()


@override_settings(REGISTRATION_MODE="invite")
def test_invitation_is_single_use_and_bound_to_its_email() -> None:
    _, token = create_invitation("Invited@Example.com")
    assert register(APIClient(), "someone-else@example.com", token).status_code == 403
    ok = register(APIClient(), "invited@example.com", token)
    assert ok.status_code == 201, ok.content
    invitation = Invitation.objects.get()
    assert invitation.used_by == User.objects.get(email="invited@example.com")
    again = register(APIClient(), "invited2@example.com", token)
    assert again.status_code == 403  # used


@override_settings(REGISTRATION_MODE="invite")
def test_expired_invitation_is_refused_and_only_a_hash_is_stored() -> None:
    invitation, token = create_invitation("late@example.com")
    assert token not in invitation.token_hash
    Invitation.objects.filter(pk=invitation.pk).update(expires_at=timezone.now() - timedelta(1))
    assert register(APIClient(), "late@example.com", token).status_code == 403


@pytest.mark.parametrize("mode", ["closed", "nonsense"])
def test_closed_or_unknown_mode_refuses_everyone(mode: str) -> None:
    _, token = create_invitation("x@example.com")
    with override_settings(REGISTRATION_MODE=mode):
        assert register(APIClient(), "x@example.com", token).status_code == 403
    assert not User.objects.filter(email="x@example.com").exists()


def test_create_invite_command_prints_a_one_time_link() -> None:
    out = StringIO()
    with override_settings(FRONTEND_URL="https://app.example"):
        call_command("create_invite", "a@example.com", "--days", "3", stdout=out)
    link = out.getvalue().strip().splitlines()[-1]
    assert link.startswith("https://app.example/register?invite=")
    assert Invitation.objects.get().email == "a@example.com"


# -- H1: GitHub account allowlist -----------------------------------------------------------


@override_settings(GITHUB_ALLOWED_ACCOUNTS=["Acme", "12345"])
def test_allowlist_matches_logins_case_insensitively_and_ids() -> None:
    assert account_allowed("acme")
    assert account_allowed("renamed", 12345)
    assert not account_allowed("evil")
    assert not account_allowed("", None)


@override_settings(GITHUB_ALLOWED_ACCOUNTS=[])
def test_empty_allowlist_allows_nobody() -> None:
    assert not account_allowed("acme", 1)


@override_settings(GITHUB_ALLOWED_ACCOUNTS=["acme"])
def test_investigation_start_refuses_accounts_off_the_allowlist() -> None:
    repo = RepositoryFactory(installation__account_login="evil")
    with pytest.raises(agent_services.InvestigationRejected, match="allowlist"):
        agent_services.start_for_repository(repo, run_id=9, github=FakeGitHub(), enqueue=False)
    assert not Investigation.objects.exists()


@override_settings(GITHUB_ALLOWED_ACCOUNTS=["acme"])
def test_webhook_ignores_accounts_off_the_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.github.test_webhooks import post, run_payload

    sent: list[Any] = []
    monkeypatch.setattr(tasks.start_from_webhook, "delay", lambda *a: sent.append(a))
    repo = RepositoryFactory(installation__account_login="evil")
    response = post(run_payload(repo))
    assert response.status_code == 200 and "allowlist" in response.json()["detail"]
    assert sent == []


@override_settings(GITHUB_ALLOWED_ACCOUNTS=["acme"])
def test_install_callback_refuses_accounts_off_the_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.github_integration import services
    from apps.github_integration.client import InstallationInfo
    from apps.github_integration.models import GitHubInstallation
    from tests.github.test_install_and_connect import FakeGitHub as InstallGitHub
    from tests.github.test_install_and_connect import _client_for, _start_install

    gh = InstallGitHub()
    gh.get_installation = lambda i: InstallationInfo(i, "evil", "User", 999)  # type: ignore[method-assign]
    monkeypatch.setattr(services, "github", lambda: gh)
    owner = OrganizationFactory().owner
    api = _client_for(owner)
    state = _start_install(api)
    response = api.get(
        "/api/github/callback/", {"state": state, "installation_id": 4242, "code": "c"}
    )
    assert response.status_code == 403 and "allowlist" in response.json()["detail"]
    assert not GitHubInstallation.objects.exists()


@override_settings(GITHUB_ALLOWED_ACCOUNTS=["acme"])
def test_connect_and_listing_refuse_installations_off_the_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.github_integration import services

    monkeypatch.setattr(services, "github", lambda: pytest.fail("GitHub must not be called"))
    repo = RepositoryFactory(installation__account_login="evil")
    api = APIClient()
    api.force_login(repo.organization.owner)
    listing = api.get(f"/api/github/installations/{repo.installation.pk}/repositories/")
    assert listing.status_code == 403 and "allowlist" in listing.json()["detail"]
    connect = api.post(
        "/api/repositories/connect/",
        {"installation": repo.installation.pk, "github_repository_id": 1},
        format="json",
    )
    assert connect.status_code == 403 and "allowlist" in connect.json()["detail"]


@override_settings(GITHUB_ALLOWED_ACCOUNTS=["acme"])
def test_a_queued_investigation_off_the_allowlist_never_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inv = InvestigationFactory(repository__installation__account_login="evil")
    monkeypatch.setattr(agent_services, "default_deps", lambda: pytest.fail("agent must not run"))
    assert agent_services.execute_investigation(inv.pk)["status"] == S.FAILED
    inv.refresh_from_db()
    assert inv.status == S.FAILED and "allowlist" in inv.status_reason


# -- H2: client IP and per-email lockout ------------------------------------------------------


def _request(remote: str, xff: str | None = None) -> Any:
    extra = {"REMOTE_ADDR": remote}
    if xff is not None:
        extra["HTTP_X_FORWARDED_FOR"] = xff
    return RequestFactory().get("/", **extra)


def test_forwarded_for_is_ignored_without_trusted_proxies() -> None:
    assert client_ip(_request("203.0.113.9", "1.2.3.4")) == "203.0.113.9"


@override_settings(TRUSTED_PROXY_COUNT=1, TRUSTED_PROXY_NETWORKS=["10.0.0.0/16"])
def test_forwarded_for_is_used_only_from_a_trusted_peer() -> None:
    # Behind the load balancer: the client's forged entry is on the left, the LB's on the right.
    assert client_ip(_request("10.0.1.5", "6.6.6.6, 198.51.100.7")) == "198.51.100.7"
    # Straight from the internet: the header is just client input.
    assert client_ip(_request("203.0.113.9", "198.51.100.7")) == "203.0.113.9"
    # Malformed or too short: the socket address.
    assert client_ip(_request("10.0.1.5", "not-an-ip")) == "10.0.1.5"
    assert client_ip(_request("10.0.1.5", "")) == "10.0.1.5"


def test_spoofed_forwarded_for_does_not_bypass_the_auth_rate_limit() -> None:
    codes = []
    for i in range(12):
        api = APIClient(HTTP_X_FORWARDED_FOR=f"10.9.{i}.{i}")
        r = api.post(
            "/api/auth/login/",
            {"email": f"nobody{i}@example.com", "password": "x"},
            format="json",
        )
        codes.append(r.status_code)
    assert 429 in codes  # auth scope is 10/min; every request had a different forged IP


@override_settings(LOGIN_FAILURE_LIMIT=10, LOGIN_FAILURE_GLOBAL_LIMIT=3)
def test_per_email_lockout_applies_across_ips_and_even_to_the_right_password() -> None:
    """A distributed attack on one email still hits the (higher) per-email limit."""
    user = UserFactory(email="victim@example.com")
    user.set_password("right-Passphrase-42")
    user.save()
    for i in range(3):
        bad = APIClient(REMOTE_ADDR=f"198.51.100.{i}").post(
            "/api/auth/login/", {"email": "Victim@example.com", "password": "wrong"}, format="json"
        )
        assert bad.status_code == 400
    locked = APIClient(REMOTE_ADDR="198.51.100.99").post(
        "/api/auth/login/",
        {"email": "victim@example.com", "password": "right-Passphrase-42"},
        format="json",
    )
    assert locked.status_code == 429


@override_settings(LOGIN_FAILURE_LIMIT=3)
def test_lockout_looks_the_same_for_unknown_emails_and_resets_on_success() -> None:
    for _ in range(3):
        APIClient().post(
            "/api/auth/login/", {"email": "ghost@example.com", "password": "x"}, format="json"
        )
    r = APIClient().post(
        "/api/auth/login/", {"email": "ghost@example.com", "password": "x"}, format="json"
    )
    assert r.status_code == 429
    user = UserFactory(email="ok@example.com")
    user.set_password("right-Passphrase-42")
    user.save()
    for password in ("wrong", "wrong", "right-Passphrase-42", "wrong", "wrong"):
        r = APIClient().post(
            "/api/auth/login/", {"email": "ok@example.com", "password": password}, format="json"
        )
    assert r.status_code == 400  # success cleared the count: 2 failures since, not 4


@override_settings(LOGIN_FAILURE_LIMIT=3, LOGIN_FAILURE_GLOBAL_LIMIT=50)
def test_failures_from_one_ip_dont_lock_the_user_out_elsewhere() -> None:
    """audit_1 L3: one attacker's failures lock that attacker's IP, not the account."""
    user = UserFactory(email="target@example.com")
    user.set_password("right-Passphrase-42")
    user.save()
    attacker = APIClient(REMOTE_ADDR="203.0.113.7")
    for _ in range(3):
        attacker.post(
            "/api/auth/login/", {"email": "target@example.com", "password": "x"}, format="json"
        )
    blocked = attacker.post(
        "/api/auth/login/",
        {"email": "target@example.com", "password": "right-Passphrase-42"},
        format="json",
    )
    assert blocked.status_code == 429
    owner = APIClient(REMOTE_ADDR="198.51.100.20").post(
        "/api/auth/login/",
        {"email": "target@example.com", "password": "right-Passphrase-42"},
        format="json",
    )
    assert owner.status_code == 200


# -- H3: pause switch, one active per repository, daily cap -----------------------------------


def test_pause_switch_blocks_new_investigations_and_the_webhook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.github.test_webhooks import post, run_payload

    repo = RepositoryFactory()
    set_paused(True, "incident")
    with pytest.raises(agent_services.InvestigationRejected, match="paused"):
        agent_services.start_for_repository(repo, run_id=9, github=FakeGitHub(), enqueue=False)
    sent: list[Any] = []
    monkeypatch.setattr(tasks.start_from_webhook, "delay", lambda *a: sent.append(a))
    assert "paused" in post(run_payload(repo)).json()["detail"]
    assert sent == []
    set_paused(False)
    inv = agent_services.start_for_repository(repo, run_id=9, github=FakeGitHub(), enqueue=False)
    assert inv.status == S.PENDING


@override_settings(BUILDFIX_INTAKE_PAUSED=True)
def test_environment_pause_wins_over_the_switch() -> None:
    set_paused(False)
    with pytest.raises(IntakeRefused) as exc, transaction.atomic():
        check_intake(RepositoryFactory())
    assert exc.value.status == 503


def test_pause_command() -> None:
    out = StringIO()
    call_command("intake", "pause", "--reason", "cost spike", stdout=out)
    assert "PAUSED cost spike" in out.getvalue()
    call_command("intake", "resume", stdout=out)
    assert out.getvalue().strip().endswith("intake: running")


def test_paused_intake_fails_queued_investigations_before_any_spend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inv = InvestigationFactory()
    set_paused(True, "incident")
    monkeypatch.setattr(agent_services, "default_deps", lambda: pytest.fail("agent must not run"))
    assert agent_services.execute_investigation(inv.pk)["status"] == S.FAILED


def test_only_one_active_investigation_per_repository() -> None:
    repo = RepositoryFactory()
    agent_services.start_for_repository(repo, run_id=9, github=FakeGitHub(), enqueue=False)
    other = FakeGitHub(run=make_run(id=10))
    with pytest.raises(agent_services.InvestigationRejected, match="already working"):
        agent_services.start_for_repository(repo, run_id=10, github=other, enqueue=False)
    # The same run again is a redelivery, not a new run.
    again = agent_services.start_for_repository(repo, run_id=9, github=FakeGitHub(), enqueue=False)
    assert Investigation.objects.count() == 1 and again.workflow_run_id == 9


def test_database_enforces_one_active_investigation_per_repository() -> None:
    repo = RepositoryFactory()
    InvestigationFactory(repository=repo)
    with pytest.raises(IntegrityError), transaction.atomic():
        InvestigationFactory(repository=repo)
    InvestigationFactory(repository=repo, status=S.COMPLETED)  # finished ones don't count


def test_retry_is_refused_while_another_investigation_is_active() -> None:
    repo = RepositoryFactory()
    old = InvestigationFactory(repository=repo, status=S.FAILED)
    InvestigationFactory(repository=repo)  # active
    api = APIClient()
    api.force_login(repo.organization.owner)
    r = api.post(f"/api/investigations/{old.pk}/retry/")
    assert r.status_code == 409 and r.json()["code"] == "repository_busy"
    old.refresh_from_db()
    assert old.status == S.FAILED


def test_retry_is_refused_while_paused() -> None:
    inv = InvestigationFactory(status=S.FAILED)
    set_paused(True)
    api = APIClient()
    api.force_login(inv.repository.organization.owner)
    r = api.post(f"/api/investigations/{inv.pk}/retry/")
    assert r.status_code == 503 and r.json()["code"] == "paused"


@override_settings(BUILDFIX_MAX_RUNS_PER_ORG_PER_DAY=3)
def test_daily_cap_counts_new_runs_and_retries_per_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tasks.run_investigation, "delay", lambda pk: None)
    org = OrganizationFactory()
    repos = [RepositoryFactory(installation__organization=org) for _ in range(3)]
    first = InvestigationFactory(repository=repos[0], status=S.FAILED)
    InvestigationFactory(repository=repos[1], status=S.COMPLETED)
    api = APIClient()
    api.force_login(org.owner)
    assert api.post(f"/api/investigations/{first.pk}/retry/").status_code == 202  # run 3
    assert runs_in_window(org.pk) == 3
    with pytest.raises(agent_services.InvestigationRejected, match="Daily limit"):
        agent_services.start_for_repository(repos[2], run_id=9, github=FakeGitHub(), enqueue=False)
    # Another organization has its own budget.
    other = agent_services.start_for_repository(
        RepositoryFactory(), run_id=9, github=FakeGitHub(), enqueue=False
    )
    assert other.pk


@override_settings(BUILDFIX_MAX_RUNS_PER_ORG_PER_DAY=1)
def test_retry_hits_the_daily_cap() -> None:
    inv = InvestigationFactory(status=S.FAILED)  # created today: 1 run used
    api = APIClient()
    api.force_login(inv.repository.organization.owner)
    r = api.post(f"/api/investigations/{inv.pk}/retry/")
    assert r.status_code == 429 and r.json()["code"] == "daily_limit"
    assert not StatusChange.objects.filter(investigation=inv, to_status=S.PENDING).exists()


@override_settings(BUILDFIX_MAX_RUNS_PER_ORG_PER_DAY=2)
def test_runs_older_than_24_hours_do_not_count() -> None:
    org = OrganizationFactory()
    repo = RepositoryFactory(installation__organization=org)
    old = InvestigationFactory(repository=repo, status=S.COMPLETED)
    Investigation.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=2))
    assert runs_in_window(org.pk) == 0


# -- M2: Django admin --------------------------------------------------------------------------


def _reload_urls() -> None:
    import config.urls

    importlib.reload(config.urls)
    clear_url_caches()


def test_admin_is_absent_when_disabled() -> None:
    try:
        with override_settings(ADMIN_ENABLED=False):
            _reload_urls()
            assert APIClient().get("/admin/login/").status_code == 404
    finally:
        _reload_urls()
    assert APIClient().get("/admin/login/").status_code == 200


# -- L1: patch modes -------------------------------------------------------------------------

REGULAR = """diff --git a/app.py b/app.py
--- a/app.py
+++ b/app.py
@@ -1 +1 @@
-x = 1
+x = 2
"""


@pytest.mark.parametrize(
    ("header", "reason"),
    [
        ("diff --git a/link b/link\nnew file mode 120000\n", "symlinks"),
        ("diff --git a/vendor b/vendor\nnew file mode 160000\n", "submodules"),
        ("diff --git a/run.sh b/run.sh\nnew file mode 100755\n", "regular files"),
        ("diff --git a/run.sh b/run.sh\nold mode 100644\nnew mode 100755\n", "mode changes"),
        ("diff --git a/link b/link\ndeleted file mode 120000\n", "symlinks"),
        ("diff --git a/link b/link\nindex 1234567..89abcde 120000\n", "symlinks"),
    ],
)
def test_patch_rules_reject_non_regular_files(header: str, reason: str) -> None:
    patch = header + "--- /dev/null\n+++ b/x\n@@ -0,0 +1 @@\n+/etc/passwd\n"
    result = check_patch_rules(patch)
    assert not result.ok and reason in result.reason


def test_patch_rules_still_accept_regular_files() -> None:
    assert check_patch_rules(REGULAR).ok
    new_file = "diff --git a/n.py b/n.py\nnew file mode 100644\n--- /dev/null\n+++ b/n.py\n@@ -0,0 +1 @@\n+x = 1\n"
    assert check_patch_rules(new_file).ok


# -- production refuses unsafe settings --------------------------------------------------------

SAFE_PROD = {
    "DJANGO_SETTINGS_MODULE": "config.settings.prod",
    "DJANGO_SECRET_KEY": "k" * 64,
    "DJANGO_ALLOWED_HOSTS": "buildfix.example",
    "DATABASE_URL": "sqlite:///:memory:",
    "GITHUB_ALLOWED_ACCOUNTS": "acme",
    "SANDBOX_ARCHIVE_STORAGE": "s3",
    "SANDBOX_ARCHIVE_BUCKET": "buildfix-handoff",
    "SANDBOX_ARCHIVE_KMS_KEY_ID": "arn:aws:kms:eu-west-1:123456789012:key/abc",
    "BYOK_ENCRYPTION_KEY": "c2VjcmV0LWVuY3J5cHRpb24ta2V5LWZvci10ZXN0cyE=",
}


def _load_prod(**overrides: str | None) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("DJANGO_", "GITHUB_", "SANDBOX_ARCHIVE_", "BYOK_"))
    }
    env.update(SAFE_PROD)
    env.update(overrides)
    env = {k: v for k, v in env.items() if v is not None}
    code = "import django; django.setup(); from django.conf import settings; print(settings.ADMIN_ENABLED, settings.SANDBOX_REQUIRED_RUNTIME, settings.REGISTRATION_MODE)"
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_production_defaults_are_closed() -> None:
    ok = _load_prod()
    assert ok.returncode == 0, ok.stderr
    assert ok.stdout.split() == ["False", "runsc", "invite"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"DJANGO_SECRET_KEY": "change-me-dev-only"},
        {"REGISTRATION_MODE": "open"},
        {"GITHUB_ALLOWED_ACCOUNTS": "*"},
        {"SANDBOX_REQUIRED_RUNTIME": "runc"},
        {"DJANGO_ALLOWED_HOSTS": "*"},
        {"TRUSTED_PROXY_COUNT": "1"},
        # M1: archives go through S3 (version-pinned, SSE-KMS) in production, never through
        # the app's own signed URLs, whose tokens would end up in access logs.
        {"SANDBOX_ARCHIVE_STORAGE": "local"},
        {"SANDBOX_ARCHIVE_STORAGE": None},
        {"SANDBOX_ARCHIVE_BUCKET": None},
        {"SANDBOX_ARCHIVE_KMS_KEY_ID": None},
        {"SANDBOX_ARCHIVE_KMS_KEY_ID": ""},
        # BYOK: user-supplied OpenAI keys can't be stored without a real encryption key.
        # Empty, not absent: settings fill absent variables from the repo's .env file.
        {"BYOK_ENCRYPTION_KEY": ""},
        {"BYOK_ENCRYPTION_KEY": "too-short"},
    ],
)
def test_production_refuses_to_start_with_unsafe_settings(
    overrides: dict[str, str | None],
) -> None:
    result = _load_prod(**overrides)
    assert result.returncode != 0
    assert (
        "unsafe production settings" in result.stderr
        or "SANDBOX_ARCHIVE" in result.stderr
        or "BYOK_ENCRYPTION_KEY" in result.stderr
    )


# -- local secrets -----------------------------------------------------------------------------


def test_gen_secrets_fills_only_placeholders_and_keeps_the_file_private(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("DJANGO_SECRET_KEY=change-me-dev-only\nPOSTGRES_PASSWORD=keep-me-1234567890\n")
    script = BACKEND.parent / "scripts" / "gen_secrets.py"
    out = subprocess.run(
        [sys.executable, "-I", str(script), str(env)], capture_output=True, text=True, check=True
    )
    values = dict(line.split("=", 1) for line in env.read_text().splitlines())
    assert values["POSTGRES_PASSWORD"] == "keep-me-1234567890"
    assert len(values["DJANGO_SECRET_KEY"]) > 50
    for key in ("REDIS_PASSWORD",):
        assert len(values[key]) >= 24
        assert values[key] not in out.stdout  # never printed
    import base64

    assert len(base64.urlsafe_b64decode(values["BYOK_ENCRYPTION_KEY"])) == 32
    assert values["BYOK_ENCRYPTION_KEY"] not in out.stdout
    assert oct(env.stat().st_mode & 0o777) == "0o600"


@override_settings(REGISTRATION_MODE="invite")
def test_invite_mode_doesnt_reveal_whether_an_email_has_an_account() -> None:
    """audit_1 L2: with or without an account, the same refusal (status and body)."""
    UserFactory(email="taken@example.com")
    taken = register(APIClient(), "taken@example.com", "made-up-token")
    free = register(APIClient(), "free@example.com", "made-up-token")
    assert taken.status_code == free.status_code == 403
    assert taken.json() == free.json()
    taken_no_invite = register(APIClient(), "taken@example.com")
    free_no_invite = register(APIClient(), "free@example.com")
    assert taken_no_invite.status_code == free_no_invite.status_code
    assert taken_no_invite.json() == free_no_invite.json()


@override_settings(REGISTRATION_MODE="invite")
def test_a_valid_invite_for_an_existing_account_is_refused_without_creating_anything() -> None:
    UserFactory(email="taken@example.com")
    _, token = create_invitation("taken@example.com")
    response = register(APIClient(), "taken@example.com", token)
    assert response.status_code == 403
    assert User.objects.filter(email="taken@example.com").count() == 1
    assert Invitation.objects.get().used_at is None
