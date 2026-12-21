"""The sandbox worker's PostgreSQL role can read and update sandbox runs and nothing else
(PostgreSQL only; `make test` on SQLite skips these)."""

import secrets

import pytest
from django.db import connection

from apps.sandbox_service.management.commands.setup_sandbox_db_role import apply_role
from apps.sandbox_service.models import SandboxRun
from tests.factories import InvestigationFactory

pytestmark = pytest.mark.django_db(transaction=True)
ROLE = "buildfix_sandbox_pytest"


@pytest.fixture
def role_conn():  # type: ignore[no-untyped-def]
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL only")
    import psycopg

    password = secrets.token_urlsafe(24)
    apply_role(ROLE, password)
    apply_role(ROLE, password)  # idempotent
    db = connection.settings_dict
    conn = psycopg.connect(
        host=db["HOST"] or "localhost",
        port=db["PORT"] or 5432,
        dbname=db["NAME"],
        user=ROLE,
        password=password,
        autocommit=True,
    )
    try:
        yield conn
    finally:
        conn.close()
        with connection.cursor() as cur:
            cur.execute(f"DROP OWNED BY {ROLE}")
            cur.execute(f"DROP ROLE {ROLE}")


def _run() -> SandboxRun:
    return SandboxRun.objects.create(
        investigation=InvestigationFactory(),
        run_number=1,
        attempt_number=1,
        kind="baseline",
        archive="inv-1-run-1/baseline.tar",
        check_command=["python", "-m", "pytest", "-q"],
        install_commands=[],
    )


def test_role_reads_and_updates_sandbox_runs(role_conn) -> None:  # type: ignore[no-untyped-def]
    run = _run()
    table = SandboxRun._meta.db_table
    rows = role_conn.execute(f"SELECT id, status FROM {table} WHERE id = %s", (run.pk,))  # noqa: S608
    assert rows.fetchone()[0] == run.pk
    role_conn.execute(
        f"UPDATE {table} SET status = 'finished', error = 'x' WHERE id = %s",  # noqa: S608
        (run.pk,),
    )
    run.refresh_from_db()
    assert run.status == "finished"


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT * FROM accounts_user",
        "SELECT * FROM investigations_investigation",
        "SELECT * FROM investigations_proposedfix",
        "UPDATE investigations_proposedfix SET patch = 'evil'",
        "UPDATE investigations_investigation SET status = 'creating_pr'",
        # not even the run's own command, archive or investigation
        "UPDATE sandbox_service_sandboxrun SET check_command = '[\"sh\"]'",
        "UPDATE sandbox_service_sandboxrun SET install_commands = '[]'",
        "UPDATE sandbox_service_sandboxrun SET archive = '../x'",
        "UPDATE sandbox_service_sandboxrun SET investigation_id = 1",
        "SELECT * FROM repositories_repository",
        "SELECT * FROM github_integration_githubinstallation",
        "SELECT * FROM django_session",
        "INSERT INTO sandbox_service_sandboxrun (id) VALUES (999999)",
        "DELETE FROM sandbox_service_sandboxrun",
        "CREATE TABLE evil (i int)",
        "ALTER TABLE sandbox_service_sandboxrun ADD COLUMN evil int",
        "CREATE ROLE evil",
    ],
)
def test_role_can_do_nothing_else(role_conn, statement: str) -> None:  # type: ignore[no-untyped-def]
    import psycopg

    _run()
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        role_conn.execute(statement)


def test_the_worker_code_path_works_with_only_this_role(role_conn) -> None:  # type: ignore[no-untyped-def]
    """services._save writes only RESULT_FIELDS: replay its UPDATE as the role."""
    from apps.sandbox_service.models import RESULT_FIELDS

    run = _run()
    table = SandboxRun._meta.db_table
    columns = [SandboxRun._meta.get_field(f).column for f in RESULT_FIELDS]
    cols = ", ".join(f"{c} = {c}" for c in columns)
    role_conn.execute(f"UPDATE {table} SET {cols} WHERE id = %s", (run.pk,))  # noqa: S608
