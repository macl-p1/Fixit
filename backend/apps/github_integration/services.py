"""GitHub App install flow and repository connection (SPEC §3.2, PLAN Phase 4).

The install callback proves the signed-in user can access the installation: the ``code``
GitHub sends back is exchanged for a one-time user token, and ``GET /user/installations``
must list the installation. A signed, single-use, session-bound ``state`` ties the callback
to the user and organization that started the install.
"""

import secrets
from typing import Any
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.sessions.backends.base import SessionBase
from django.core import signing
from django.db import IntegrityError, transaction

from apps.accounts.models import User
from apps.organizations.models import Organization
from apps.organizations.services import is_org_admin
from apps.repositories.models import Repository

from .allowlist import account_allowed, installation_allowed
from .client import GitHubError
from .factory import get_github_client
from .models import GitHubInstallation

STATE_SALT = "buildfix.github-install"
SESSION_KEY = "github_install_nonce"


class InstallError(Exception):
    """`code` is a fixed identifier that is safe to put in a redirect URL (no message text)."""

    def __init__(self, message: str, status: int = 400, code: str = "install_failed") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def github() -> Any:
    """The App client. Patched in tests."""
    return get_github_client()


def install_url(user: User, organization: Organization, session: SessionBase) -> str:
    if not settings.GITHUB_APP_SLUG:
        raise InstallError("GITHUB_APP_SLUG is not configured.", 503)
    if not is_org_admin(user, organization.pk):
        raise InstallError(
            "Only owners and admins can install the GitHub App.", 403, code="forbidden"
        )
    nonce = secrets.token_urlsafe(16)
    session[SESSION_KEY] = nonce
    state = signing.dumps({"u": user.pk, "o": organization.pk, "n": nonce}, salt=STATE_SALT)
    query = urlencode({"state": state})
    return f"https://github.com/apps/{settings.GITHUB_APP_SLUG}/installations/new?{query}"


def _check_state(user: User, state: str, session: SessionBase) -> int:
    """Return the organization id from a valid state. The session nonce is used up either way."""
    nonce = session.pop(SESSION_KEY, None)
    try:
        data = signing.loads(state, salt=STATE_SALT, max_age=settings.GITHUB_INSTALL_STATE_MAX_AGE)
    except signing.BadSignature as exc:  # includes SignatureExpired
        raise InstallError(
            "Invalid or expired install state. Start the install again.", code="state"
        ) from exc
    if not isinstance(data, dict) or data.get("u") != user.pk or not nonce:
        raise InstallError(
            "This install link belongs to another session. Start again.", code="state"
        )
    if not secrets.compare_digest(str(data.get("n", "")), str(nonce)):
        raise InstallError(
            "This install link was already used. Start the install again.", code="state"
        )
    return int(data["o"])


def complete_install(
    user: User,
    *,
    state: str,
    session: SessionBase,
    installation_id: int | None,
    code: str,
    setup_action: str,
) -> GitHubInstallation | None:
    """Link an installation to the organization that started the install.

    Returns None when the install is waiting for an organization owner's approval.
    """
    org_id = _check_state(user, state, session)
    if not is_org_admin(user, org_id):
        raise InstallError(
            "Only owners and admins can install the GitHub App.", 403, code="forbidden"
        )
    if setup_action == "request" and installation_id is None:
        return None
    if installation_id is None or not code:
        raise InstallError(
            "GitHub did not send an installation ID and authorization code.", code="missing_params"
        )

    gh = github()
    try:
        user_token = gh.exchange_oauth_code(code)
        accessible = gh.user_installation_ids(user_token)
    except GitHubError as exc:
        raise InstallError(
            f"Could not verify the installation with GitHub: {exc}", code="verify_failed"
        ) from exc
    if installation_id not in accessible:
        raise InstallError(
            "Your GitHub account cannot access this installation.", 403, code="no_access"
        )
    info = gh.get_installation(installation_id)
    if not account_allowed(info.account_login, info.account_id):
        raise InstallError(
            "This GitHub account isn't on the private-beta allowlist.",
            403,
            code="account_not_allowed",
        )

    with transaction.atomic():
        existing = GitHubInstallation.objects.select_for_update().filter(
            installation_id=installation_id
        )
        current = existing.first()
        if current is not None:
            if current.organization_id != org_id:
                raise InstallError(
                    "This installation is linked to another organization.",
                    409,
                    code="linked_elsewhere",
                )
            current.account_login, current.account_type = info.account_login, info.account_type
            current.account_id = info.account_id
            current.suspended_at = None
            current.save(
                update_fields=["account_login", "account_type", "account_id", "suspended_at"]
            )
            return current
        return GitHubInstallation.objects.create(
            organization_id=org_id,
            installation_id=installation_id,
            account_login=info.account_login,
            account_type=info.account_type,
            account_id=info.account_id,
        )


def _require_allowed(installation: GitHubInstallation) -> None:
    if not installation_allowed(installation):
        raise InstallError(
            "This GitHub account isn't on the private-beta allowlist.",
            403,
            code="account_not_allowed",
        )


def available_repositories(installation: GitHubInstallation) -> list[dict[str, Any]]:
    _require_allowed(installation)
    repos = github().list_installation_repositories(installation.installation_id)
    connected = set(
        Repository.objects.filter(
            github_repository_id__in=[r.id for r in repos],
            organization=installation.organization,
            is_active=True,
        ).values_list("github_repository_id", flat=True)
    )
    return [
        {
            "github_repository_id": r.id,
            "name": r.name,
            "full_name": r.full_name,
            "default_branch": r.default_branch,
            "connected": r.id in connected,
        }
        for r in repos
    ]


def connect_repository(
    user: User, installation: GitHubInstallation, github_repository_id: int
) -> tuple[Repository, bool]:
    """Connect (or reconnect) a repository the installation can see. Returns (repo, created)."""
    if not is_org_admin(user, installation.organization_id):
        raise InstallError("Only owners and admins can connect repositories.", 403)
    if installation.suspended_at is not None:
        raise InstallError("This installation is suspended on GitHub.", 409)
    _require_allowed(installation)
    repos = github().list_installation_repositories(installation.installation_id)
    info = next((r for r in repos if r.id == github_repository_id), None)
    if info is None:
        raise InstallError("The GitHub App cannot access that repository.")

    try:
        with transaction.atomic():
            repo, created = Repository.objects.select_for_update().get_or_create(
                github_repository_id=info.id,
                defaults={
                    "organization": installation.organization,
                    "installation": installation,
                    "name": info.name,
                    "full_name": info.full_name,
                    "default_branch": info.default_branch,
                },
            )
            if not created:
                if repo.organization_id != installation.organization_id:
                    raise InstallError("This repository is connected to another organization.", 409)
                repo.installation = installation
                repo.name, repo.full_name = info.name, info.full_name
                repo.default_branch, repo.is_active = info.default_branch, True
                repo.save()
    except IntegrityError as exc:
        raise InstallError("This repository is connected to another organization.", 409) from exc
    return repo, created


def disconnect_repository(user: User, repository: Repository) -> None:
    if not is_org_admin(user, repository.organization_id):
        raise InstallError("Only owners and admins can disconnect repositories.", 403)
    repository.is_active = False
    repository.save(update_fields=["is_active"])
