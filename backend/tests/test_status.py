"""Investigation lifecycle (SPEC §7): allowed edges work, others are refused, all are recorded."""

import itertools

import pytest
from django.test import override_settings

from apps.investigations.models import Investigation, StatusChange
from apps.investigations.models import InvestigationStatus as S
from apps.investigations.status import (
    FINAL_STATUSES,
    InvalidTransition,
    RetryLimitReached,
    StaleStatus,
    transition,
)
from tests.factories import InvestigationFactory

pytestmark = pytest.mark.django_db

NON_FINAL = [
    S.PENDING,
    S.FETCHING_LOGS,
    S.ANALYZING,
    S.GENERATING_PATCH,
    S.VALIDATING,
    S.RETRYING,
    S.CREATING_PR,
]
ALLOWED = {
    (S.PENDING, S.FETCHING_LOGS),
    (S.FETCHING_LOGS, S.ANALYZING),
    (S.FETCHING_LOGS, S.UNABLE_TO_FIX),
    (S.ANALYZING, S.GENERATING_PATCH),
    (S.ANALYZING, S.UNABLE_TO_FIX),
    (S.GENERATING_PATCH, S.VALIDATING),
    (S.GENERATING_PATCH, S.RETRYING),
    (S.GENERATING_PATCH, S.UNABLE_TO_FIX),
    (S.VALIDATING, S.CREATING_PR),
    (S.VALIDATING, S.RETRYING),
    (S.VALIDATING, S.UNABLE_TO_FIX),
    (S.RETRYING, S.GENERATING_PATCH),
    (S.RETRYING, S.UNABLE_TO_FIX),
    (S.CREATING_PR, S.COMPLETED),
} | {(src, S.FAILED) for src in NON_FINAL}


def test_final_statuses() -> None:
    assert {S.COMPLETED, S.FAILED, S.UNABLE_TO_FIX} == FINAL_STATUSES


@pytest.mark.parametrize(("src", "dst"), sorted(ALLOWED))
def test_allowed_transitions_are_applied_and_recorded(src: S, dst: S) -> None:
    inv = InvestigationFactory(status=src)
    transition(inv, dst, reason="because")
    inv.refresh_from_db()
    assert inv.status == dst
    assert inv.status_reason == "because"
    change = StatusChange.objects.get(investigation=inv)
    assert (change.from_status, change.to_status, change.reason) == (src, dst, "because")


@pytest.mark.parametrize(("src", "dst"), sorted(set(itertools.product(S, S)) - ALLOWED))
def test_forbidden_transitions(src: S, dst: S) -> None:
    inv = InvestigationFactory(status=src)
    with pytest.raises(InvalidTransition):
        transition(inv, dst)
    inv.refresh_from_db()
    assert inv.status == src
    assert not StatusChange.objects.filter(investigation=inv).exists()


def test_timestamps() -> None:
    inv = InvestigationFactory()
    transition(inv, S.FETCHING_LOGS)
    assert inv.started_at is not None and inv.completed_at is None
    transition(inv, S.FAILED, reason="boom")
    inv.refresh_from_db()
    assert inv.completed_at is not None


def test_full_happy_path_history() -> None:
    inv = InvestigationFactory()
    path = [
        S.FETCHING_LOGS,
        S.ANALYZING,
        S.GENERATING_PATCH,
        S.VALIDATING,
        S.RETRYING,
        S.GENERATING_PATCH,
        S.VALIDATING,
        S.CREATING_PR,
        S.COMPLETED,
    ]
    for status in path:
        transition(inv, status)
    history = list(
        StatusChange.objects.filter(investigation=inv).values_list("to_status", flat=True)
    )
    assert history == path
    inv.refresh_from_db()
    assert inv.retry_count == 1


@override_settings(BUILDFIX_MAX_PATCH_ATTEMPTS=3)
def test_at_most_three_patch_attempts() -> None:
    inv = InvestigationFactory(status=S.VALIDATING)
    transition(inv, S.RETRYING)  # attempt 2 next
    transition(inv, S.GENERATING_PATCH)
    transition(inv, S.VALIDATING)
    transition(inv, S.RETRYING)  # attempt 3 next
    transition(inv, S.GENERATING_PATCH)
    transition(inv, S.VALIDATING)
    with pytest.raises(RetryLimitReached):
        transition(inv, S.RETRYING)  # a 4th attempt is refused
    transition(inv, S.UNABLE_TO_FIX, reason="3 attempts failed")
    inv.refresh_from_db()
    assert inv.retry_count == 2
    assert inv.status == S.UNABLE_TO_FIX


def test_stale_in_memory_status_is_refused() -> None:
    """Two workers racing on one investigation: the second sees a stale status."""
    inv = InvestigationFactory(status=S.ANALYZING)
    other_copy = Investigation.objects.get(pk=inv.pk)
    transition(inv, S.FAILED, reason="first")
    with pytest.raises(StaleStatus):
        transition(other_copy, S.GENERATING_PATCH)
    inv.refresh_from_db()
    assert inv.status == S.FAILED and inv.status_reason == "first"
    assert StatusChange.objects.filter(investigation=inv).count() == 1


@pytest.mark.django_db
def test_a_worker_from_an_earlier_run_cannot_move_the_new_run() -> None:
    """audit_2 L4: the compare-and-swap includes the run number, not just the status."""
    inv = InvestigationFactory(status=S.ANALYZING)
    stale = Investigation.objects.get(pk=inv.pk)  # the old worker's copy
    Investigation.objects.filter(pk=inv.pk).update(run_number=inv.run_number + 1)
    with pytest.raises(StaleStatus):
        transition(stale, S.GENERATING_PATCH)


def test_the_stuck_threshold_must_outlast_the_agent_hard_limit() -> None:
    """audit_2 L4: the reaper may only fail (and auto-retry) a run once its worker is gone."""
    from django.test import override_settings

    from apps.agent_service.checks import check_stuck_threshold

    with override_settings(STUCK_INVESTIGATION_MINUTES=5, AGENT_TIMEOUT_SECONDS=600):
        assert [e.id for e in check_stuck_threshold(None)] == ["buildfix.E001"]
    with override_settings(STUCK_INVESTIGATION_MINUTES=30, AGENT_TIMEOUT_SECONDS=600):
        assert check_stuck_threshold(None) == []
