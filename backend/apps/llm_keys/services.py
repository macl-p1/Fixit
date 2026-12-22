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
from .models import KeyScope, LLMKey, Provider

_KEY_SHAPE = re.compile(r"sk-[A-Za-z0-9_-]{20,200}")
_OPENROUTER_PREFIX = "sk-or-"
# "author/model" with an optional ":variant", e.g. "z-ai/glm-5.3:free".
_MODEL_ID = re.compile(
    r"[a-z0-9][a-z0-9._-]{0,60}/[A-Za-z0-9][A-Za-z0-9._-]{0,100}(?::[a-z0-9-]{1,30})?"
)
_NVIDIA_KEY = re.compile(r"nvapi-[A-Za-z0-9_-]{20,200}")
_PROVIDER_NAMES = {
    Provider.OPENAI: "OpenAI",
    Provider.OPENROUTER: "OpenRouter",
    Provider.NVIDIA: "NVIDIA",
}


class InvalidKey(ValueError):
    """Not shaped like an OpenAI API key (nothing was sent anywhere)."""


class KeyCheckFailed(Exception):
    """OpenAI answered, and this key won't work for BuildFix."""


class KeyUnverified(Exception):
    """OpenAI couldn't be reached to check the key (try again)."""


class KeyUnusable(Exception):
    """The chosen stored key can't be used for a run (it fails the run, no fallback)."""


def normalize(api_key: str, provider: str = Provider.OPENAI) -> str:
    value = (api_key or "").strip()
    if provider == Provider.NVIDIA:
        if not _NVIDIA_KEY.fullmatch(value):
            raise InvalidKey(
                "That doesn't look like an NVIDIA API key (it should start with nvapi-)."
            )
        return value
    if _NVIDIA_KEY.fullmatch(value):
        raise InvalidKey("That's an NVIDIA key: choose NVIDIA as the provider.")
    if provider == Provider.OPENROUTER:
        if not (_KEY_SHAPE.fullmatch(value) and value.startswith(_OPENROUTER_PREFIX)):
            raise InvalidKey(
                "That doesn't look like an OpenRouter API key (it should start with sk-or-)."
            )
        return value
    if not _KEY_SHAPE.fullmatch(value):
        raise InvalidKey("That doesn't look like an OpenAI API key (it should start with sk-).")
    if value.startswith(_OPENROUTER_PREFIX):
        raise InvalidKey("That's an OpenRouter key: choose OpenRouter as the provider.")
    return value


def normalize_model(model: str, provider: str) -> str:
    """The model a key's runs use: OpenAI keys use BUILDFIX_LLM_MODEL (stored as ""); an
    OpenRouter key needs an "author/model[:variant]" ID, defaulting to OPENROUTER_DEFAULT_MODEL."""
    defaults = {
        Provider.OPENROUTER: str(settings.OPENROUTER_DEFAULT_MODEL),
        Provider.NVIDIA: str(settings.NVIDIA_DEFAULT_MODEL),
    }
    if provider not in defaults:
        return ""
    value = (model or "").strip() or defaults[Provider(provider)]
    if len(value) > 200 or not _MODEL_ID.fullmatch(value):
        raise InvalidKey(
            f"That doesn't look like an {provider_name(provider)} model ID "
            f"(like {defaults[Provider(provider)]})."
        )
    return value


_OPENAI_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,99}")


def normalize_strong_model(model: str, provider: str) -> str:
    """Optional: "" keeps one model for every step. OpenAI names look like ``gpt-5.5``;
    OpenRouter and NVIDIA ones like ``author/model[:variant]``."""
    value = (model or "").strip()
    if not value:
        return ""
    pattern = _OPENAI_MODEL if provider == Provider.OPENAI else _MODEL_ID
    if len(value) > 200 or not pattern.fullmatch(value):
        raise InvalidKey(f"That doesn't look like an {provider_name(provider)} model ID.")
    return value


def provider_name(provider: str) -> str:
    return _PROVIDER_NAMES.get(Provider(provider), "OpenAI") if provider else "OpenAI"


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


def openrouter_check(api_key: str, model: str) -> None:
    """One free request: does OpenRouter accept this key? (``GET /key`` describes the key.)
    The model ID is only checked for shape; a wrong one fails the first run clearly."""
    import openai

    client = openai.OpenAI(
        api_key=api_key, base_url=settings.OPENROUTER_BASE_URL, max_retries=1, timeout=15.0
    )
    try:
        client.get("/key", cast_to=object)
    except openai.AuthenticationError:
        raise KeyCheckFailed("OpenRouter rejected this key (401).") from None
    except openai.PermissionDeniedError:
        raise KeyCheckFailed("OpenRouter refused this key (403).") from None
    except openai.RateLimitError:
        raise KeyCheckFailed("OpenRouter says this key is rate-limited (429).") from None
    except openai.APIConnectionError:
        raise KeyUnverified("Couldn't reach OpenRouter to check the key. Try again.") from None
    except openai.APIStatusError as exc:
        raise KeyCheckFailed(f"OpenRouter returned {exc.status_code} for this key.") from None


def nvidia_check(api_key: str, model: str) -> None:
    """One 1-token request: does NVIDIA accept this key for this model? (The hosted API has no
    free key-info call; this costs one request against the key's rate limit.)"""
    import openai

    client = openai.OpenAI(
        api_key=api_key, base_url=settings.NVIDIA_BASE_URL, max_retries=1, timeout=30.0
    )
    try:
        client.chat.completions.create(
            model=model, messages=[{"role": "user", "content": "ok"}], max_tokens=1
        )
    except openai.AuthenticationError:
        raise KeyCheckFailed("NVIDIA rejected this key (401).") from None
    except openai.PermissionDeniedError:
        raise KeyCheckFailed(f"This key isn't allowed to use {model} (403).") from None
    except openai.NotFoundError:
        raise KeyCheckFailed(f"NVIDIA has no model {model} for this key.") from None
    except openai.RateLimitError:
        raise KeyCheckFailed("NVIDIA says this key is rate-limited (429).") from None
    except openai.APIConnectionError:
        raise KeyUnverified("Couldn't reach NVIDIA to check the key. Try again.") from None
    except openai.APIStatusError as exc:
        raise KeyCheckFailed(f"NVIDIA returned {exc.status_code} for this key.") from None


def check_key(provider: str, api_key: str, model: str) -> None:
    if provider == Provider.NVIDIA:
        nvidia_check(api_key, model)
    elif provider == Provider.OPENROUTER:
        openrouter_check(api_key, model)
    else:
        openai_check(api_key, settings.BUILDFIX_LLM_MODEL)


def store_key(
    *,
    actor: User,
    scope: str,
    organization: Organization | None,
    api_key: str,
    provider: str = Provider.OPENAI,
    model: str = "",
    strong_model: str = "",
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
        row.provider = provider
        row.model = model
        row.strong_model = strong_model
        row.created_by = actor
        row.last_checked_at = timezone.now()
        row.last_error = ""
        row.save()
    return row


def save_key(
    *,
    actor: User,
    scope: str,
    organization: Organization | None,
    api_key: str,
    provider: str = Provider.OPENAI,
    model: str = "",
    strong_model: str = "",
) -> LLMKey:
    """Check with the provider, then store. Nothing is stored if the check fails."""
    value = normalize(api_key, provider)
    chosen = normalize_model(model, provider)
    strong = normalize_strong_model(strong_model, provider)
    check_key(provider, value, chosen)
    return store_key(
        actor=actor,
        scope=scope,
        organization=organization,
        api_key=value,
        provider=provider,
        model=chosen,
        strong_model=strong,
    )


def recheck(row: LLMKey) -> LLMKey:
    """Check a stored key again; records the outcome on the row (never the key)."""
    try:
        check_key(row.provider, decrypt(row.ciphertext, row.owner_label), row.model)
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
    provider: str = Provider.OPENAI
    model: str = ""  # "" = BUILDFIX_LLM_MODEL
    strong_model: str = ""  # "" = no separate model for root cause and patch


def resolve_for(investigation: Investigation) -> ResolvedKey:
    """The key that pays for this run (see the module docstring). Raises KeyUnusable if the
    chosen stored key can't be decrypted; returns BuildFix's key (possibly empty) otherwise."""
    from apps.investigations.models import LLMKeySource

    candidates: list[tuple[LLMKey | None, str, str]] = []
    if investigation.started_by_id is not None:
        personal = LLMKey.objects.filter(
            scope=KeyScope.PERSONAL, user_id=investigation.started_by_id
        ).first()
        candidates.append((personal, LLMKeySource.PERSONAL, "your {provider} key"))
    org_key = LLMKey.objects.filter(
        scope=KeyScope.ORGANIZATION, organization_id=investigation.repository.organization_id
    ).first()
    candidates.append((org_key, LLMKeySource.ORGANIZATION, "the organization's {provider} key"))
    for row, source, template in candidates:
        if row is None:
            continue
        label = template.format(provider=provider_name(row.provider))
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
            provider=row.provider,
            model=row.model,
            strong_model=row.strong_model,
        )
    return ResolvedKey(source=LLMKeySource.PLATFORM, api_key=settings.OPENAI_API_KEY)
