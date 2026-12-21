"""The per-test-results migrations go forward and back, with the new statuses in the data."""

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = [
    ("investigations", "0002_alter_proposedfix_options_and_more"),
    ("sandbox_service", "0001_initial"),
]
AFTER = [("investigations", "0003_per_test_results"), ("sandbox_service", "0002_per_test_results")]


def migrate(targets: list[tuple[str, str]]) -> MigrationExecutor:
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate(targets)
    executor.loader.build_graph()
    return executor


def test_rollback_with_new_statuses_then_forward_again() -> None:
    from tests.factories import InvestigationFactory, ProposedFixFactory

    inv = InvestigationFactory()
    partial = ProposedFixFactory(
        investigation=inv,
        attempt_number=1,
        validation_status="passed_with_preexisting_failures",
        validation_report={"policy_version": 2},
    )
    unsure = ProposedFixFactory(
        investigation=inv, attempt_number=2, validation_status="inconclusive"
    )
    full = ProposedFixFactory(investigation=inv, attempt_number=3, validation_status="passed")

    executor = migrate(BEFORE)  # narrows validation_status back to 16 characters
    old = executor.loader.project_state(BEFORE).apps.get_model("investigations", "ProposedFix")
    statuses = dict(old.objects.values_list("pk", "validation_status"))
    assert statuses == {partial.pk: "failed", unsure.pk: "failed", full.pk: "passed"}
    old_runs = executor.loader.project_state(BEFORE).apps.get_model("sandbox_service", "SandboxRun")
    assert "test_results" not in {f.name for f in old_runs._meta.get_fields()}

    migrate(AFTER)
    new = executor.loader.project_state(AFTER).apps.get_model("investigations", "ProposedFix")
    assert new.objects.get(pk=full.pk).validation_report == {}  # safe default for old rows
    assert new.objects.get(pk=partial.pk).validation_status == "failed"
