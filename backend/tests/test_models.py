"""Model defaults and database constraints (SPEC §5.1)."""

from collections.abc import Callable

import pytest
from django.db import IntegrityError, transaction

from apps.investigations.models import InvestigationStatus, ValidationStatus
from tests.factories import (
    GitHubInstallationFactory,
    InvestigationFactory,
    ProposedFixFactory,
    PullRequestFactory,
    RepositoryFactory,
)

pytestmark = pytest.mark.django_db


def raises_integrity(fn: Callable[[], object]) -> None:
    with pytest.raises(IntegrityError), transaction.atomic():
        fn()


def test_installation_and_repository_ids_are_unique() -> None:
    inst = GitHubInstallationFactory(installation_id=42)
    raises_integrity(lambda: GitHubInstallationFactory(installation_id=42))
    RepositoryFactory(installation=inst, github_repository_id=7)
    raises_integrity(lambda: RepositoryFactory(installation=inst, github_repository_id=7))


def test_no_duplicate_investigation_for_the_same_workflow_run() -> None:
    inv = InvestigationFactory(workflow_run_id=1)
    raises_integrity(
        lambda: InvestigationFactory(repository=inv.repository, workflow_run_id=1, run_attempt=2)
    )
    # Same run id in a different repository is a different run.
    InvestigationFactory(workflow_run_id=1)


def test_new_investigation_defaults() -> None:
    inv = InvestigationFactory()
    assert inv.status == InvestigationStatus.PENDING
    assert inv.retry_count == 0
    assert inv.affected_files == []
    assert inv.started_at is None and inv.completed_at is None


def test_one_fix_per_attempt_number() -> None:
    fix = ProposedFixFactory(attempt_number=1)
    assert fix.validation_status == ValidationStatus.PENDING
    raises_integrity(lambda: ProposedFixFactory(investigation=fix.investigation, attempt_number=1))
    ProposedFixFactory(investigation=fix.investigation, attempt_number=2)


def test_at_most_one_pull_request_per_investigation() -> None:
    pr = PullRequestFactory()
    raises_integrity(lambda: PullRequestFactory(investigation=pr.investigation))
