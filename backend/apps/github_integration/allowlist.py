"""Which GitHub accounts BuildFix may act for (private beta, CLAUDE.md invariant 9).

GITHUB_ALLOWED_ACCOUNTS lists GitHub accounts (users or organizations) whose installations
BuildFix will link, connect and investigate. Entries are logins or numeric account IDs
(IDs survive renames). ``*`` allows every account (tests only). Empty = nobody: fail closed.
"""

from collections.abc import Iterable

from django.conf import settings


def _entries() -> set[str]:
    raw: Iterable[str] = settings.GITHUB_ALLOWED_ACCOUNTS or ()
    return {str(e).strip().lower() for e in raw if str(e).strip()}


def account_allowed(login: str, account_id: int | None = None) -> bool:
    entries = _entries()
    if "*" in entries:
        return True
    if account_id is not None and str(account_id) in entries:
        return True
    return bool(login) and login.strip().lower() in entries


def installation_allowed(installation: object) -> bool:
    return account_allowed(
        str(getattr(installation, "account_login", "") or ""),
        getattr(installation, "account_id", None),
    )
