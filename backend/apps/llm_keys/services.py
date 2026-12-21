"""Bring-your-own OpenAI keys: check, store, re-check, and pick the key for a run.

Which key pays for an investigation (``resolve_for``):
  1. the individual key of the user who started or retried it, if they have one;
  2. otherwise the organization's key, if it has one;
  3. otherwise BuildFix's own key (settings.OPENAI_API_KEY).
Runs from GitHub webhooks have no starting user, so they use 2 or 3. A chosen key that fails
fails the run clearly; there is never a fallback to another key.

The plaintext key exists only in memory: from the request to the encrypted row, and from the
row to the OpenAI client of one run. Messages here never contain it.
"""

import re
from dataclasses import dataclass, field
from typing import Any

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.investigations.models import Investigation
from apps.organizations.models import Organization

from .crypto import KeyDecryptError, decrypt, encrypt
from .models import KeyScope, LLMKey

_KEY_SHAPE = re.compile(r"sk-[A-Za-z0-9_-]{20,200}")


class InvalidKey(ValueError):
    """Not shaped like an OpenAI API key (nothing was sent anywhere)."""


class KeyCheckFailed(Exception):
    """OpenAI answered, and this key won't work for BuildFix."""


class KeyUnverified(Exception):
    """OpenAI couldn't be reached to check the key (try again)."""


class KeyUnusable(Exception):
    """The chosen stored key can't be used for a run (it fails the run, no fallback)."""


def normalize(api_key: str) -> str:
    value = (api_key or "").strip()
    if not _KEY_SHAPE.fullmatch(value):
        raise InvalidKey("That doesn't look like an OpenAI API key (it should start with sk-).")
    return value


def openai_check(api_key: str, model: str) -> None:
    """One request that costs no tokens: can this key see the model BuildFix uses?"""
    import openai

    client = openai.OpenAI(api_key=api_key, max_retries=1, timeout=15.0)
    try:
        client.models.retrieve(model)
    except openai.AuthenticationError:
        raise KeyCheckFailed("OpenAI rejected this key (401).") from None
    except openai.PermissionDeniedError:
        raise KeyCheckFailed(f"This key isn't allowed to use {model} (403).") from None
    except openai.NotFoundError:
        raise KeyCheckFailed(f"This key has no access to {model}.") from None
    except openai.RateLimitError:
        raise KeyCheckFailed(
            "OpenAI says this key is out of credit or rate-limited (429)."
        ) from None
    except openai.APIConnectionError:
        raise KeyUnverified("Couldn't reach OpenAI to check the key. Try again.") from None
    except openai.APIStatusError as exc:
        raise KeyCheckFailed(f"OpenAI returned {exc.status_code} for this key.") from None


def store_key(
    *, actor: User, scope: str, organization: Organization | None, api_key: str
) -> LLMKey:
    """Encrypt and store (or replace) a key that has already been normalized and checked."""
    lookup: dict[str, Any]
    if scope == KeyScope.ORGANIZATION:
        assert organization is not None  # noqa: S101 - the view validates this
        lookup = {"organization": organization}
        owner = f"org:{organization.pk}"
    else:
        lookup = {"user": actor}
        owner = f"user:{actor.pk}"
    with transaction.atomic():
        row = LLMKey.objects.select_for_update().filter(scope=scope, **lookup).first()
        if row is None:
            row = LLMKey(scope=scope, **lookup)
        row.ciphertext = encrypt(api_key, owner)
        row.last4 = api_key[-4:]
        row.created_by = actor
        row.last_checked_at = timezone.now()
        row.last_error = ""
        row.save()
    return row


def save_key(*, actor: User, scope: str, organization: Organization | None, api_key: str) -> LLMKey:
    """Check with OpenAI, then store. Nothing is stored if the check fails."""
    value = normalize(api_key)
    openai_check(value, settings.BUILDFIX_LLM_MODEL)
    return store_key(actor=actor, scope=scope, organization=organization, api_key=value)


def recheck(row: LLMKey) -> LLMKey:
    """Check a stored key again; records the outcome on the row (never the key)."""
    try:
        openai_check(decrypt(row.ciphertext, row.owner_label), settings.BUILDFIX_LLM_MODEL)
        row.last_error = ""
    except KeyCheckFailed as exc:
        row.last_error = str(exc)[:300]
    except KeyDecryptError:
        row.last_error = "The stored key can't be read any more. Save it again."
    except KeyUnverified as exc:
        row.last_error = str(exc)[:300]
    row.last_checked_at = timezone.now()
    row.save(update_fields=["last_error", "last_checked_at", "updated_at"])
    return row


def record_failure(row_id: int, message: str) -> None:
    LLMKey.objects.filter(pk=row_id).update(
        last_error=message[:300], last_checked_at=timezone.now()
    )


@dataclass(frozen=True)
class ResolvedKey:
    source: str  # Investigation.LLMKeySource value
    api_key: str = field(repr=False)
    row_id: int | None = None
    user_id: int | None = None
    label: str = "BuildFix's OpenAI key"


def resolve_for(investigation: Investigation) -> ResolvedKey:
    """The key that pays for this run (see the module docstring). Raises KeyUnusable if the
    chosen stored key can't be decrypted; returns BuildFix's key (possibly empty) otherwise."""
    from apps.investigations.models import LLMKeySource

    candidates: list[tuple[LLMKey | None, str, str]] = []
    if investigation.started_by_id is not None:
        personal = LLMKey.objects.filter(
            scope=KeyScope.PERSONAL, user_id=investigation.started_by_id
        ).first()
        candidates.append((personal, LLMKeySource.PERSONAL, "your OpenAI key"))
    org_key = LLMKey.objects.filter(
        scope=KeyScope.ORGANIZATION, organization_id=investigation.repository.organization_id
    ).first()
    candidates.append((org_key, LLMKeySource.ORGANIZATION, "the organization's OpenAI key"))
    for row, source, label in candidates:
        if row is None:
            continue
        try:
            api_key = decrypt(row.ciphertext, row.owner_label)
        except KeyDecryptError:
            raise KeyUnusable(
                f"Using {label} failed: it can't be read any more. Save it again in Settings."
            ) from None
        return ResolvedKey(
            source=source,
            api_key=api_key,
            row_id=row.pk,
            user_id=row.user_id,
            label=label,
        )
    return ResolvedKey(source=LLMKeySource.PLATFORM, api_key=settings.OPENAI_API_KEY)
