"""Which errors are worth an automatic retry (owner's decision, 2026-12-22).

A run that ends ``failed`` because of a *transient* error (a network blip, an overloaded API,
a sandbox hiccup) is started again automatically, up to BUILDFIX_AUTO_RETRIES times. Errors that
would fail the same way again are not retried: a rejected OpenAI key or exhausted quota, GitHub
4xx answers (missing permission, branch conflict, not found), BuildFix's own refusals, model
refusals, and unknown exceptions (most likely bugs, which repeat).
"""

from __future__ import annotations

import httpx

from apps.github_integration.client import GitHubError

from .llm.base import LLMError, LLMIncomplete, LLMOutputLimit, LLMRefusal

_RETRYABLE_HTTP = frozenset({408, 409, 425, 429})


def _status_transient(status: int | None) -> bool:
    return status is None or status >= 500 or status in _RETRYABLE_HTTP


def _openai_cause_transient(cause: BaseException | None) -> bool:
    import openai

    if isinstance(cause, openai.APIConnectionError):  # includes APITimeoutError
        return True
    if isinstance(cause, openai.APIStatusError):
        code = cause.body.get("code", "") if isinstance(cause.body, dict) else ""
        if code == "insufficient_quota":
            return False
        return cause.status_code >= 500 or cause.status_code in _RETRYABLE_HTTP
    return isinstance(cause, ValueError)  # unparsable model output: often fine next time


def is_transient(exc: BaseException) -> bool:
    from .pull_requests import PullRequestError

    if isinstance(exc, PullRequestError):
        return False  # BuildFix's own refusals and GitHub 403s: same answer next time
    if isinstance(exc, GitHubError):
        return _status_transient(exc.status)
    if isinstance(exc, (LLMRefusal, LLMOutputLimit)):
        return False  # a refusal, or a request too big for the output budget, repeats
    if isinstance(exc, LLMIncomplete):
        return True
    if isinstance(exc, LLMError):
        return _openai_cause_transient(exc.__cause__)
    if isinstance(exc, (TimeoutError, ConnectionError, httpx.TransportError)):
        return True
    try:
        from celery.exceptions import SoftTimeLimitExceeded
    except ImportError:  # pragma: no cover - celery is a dependency
        return False
    return isinstance(exc, SoftTimeLimitExceeded)
