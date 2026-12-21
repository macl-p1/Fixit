"""Create or update the sandbox worker's least-privilege PostgreSQL role (SPEC §3.6).

The sandbox worker holds the Docker socket (root on its host), so it gets a database role
that can only read sandbox runs and update their result columns: no other table, not the
command, archive or investigation columns, no inserts or deletes, no DDL.
Run after ``migrate`` with the owner's credentials (``make migrate`` does it). Idempotent.
"""

from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from apps.sandbox_service.models import RESULT_FIELDS, SandboxRun


def apply_role(name: str, password: str) -> None:
    from psycopg import sql

    if connection.vendor != "postgresql":
        raise CommandError("the sandbox database role needs PostgreSQL")
    if not name.isidentifier() or len(password) < 16:
        raise CommandError("SANDBOX_DB_USER must be an identifier and the password ≥ 16 chars")
    role, table = sql.Identifier(name), sql.Identifier(SandboxRun._meta.db_table)
    database = sql.Identifier(connection.settings_dict["NAME"])
    connection.ensure_connection()
    raw = connection.connection
    with raw.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,))
        verb = "ALTER" if cur.fetchone() else "CREATE"
        cur.execute(
            sql.SQL(
                "{} ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
                "NOBYPASSRLS NOINHERIT CONNECTION LIMIT 10 PASSWORD {}"
            ).format(sql.SQL(verb), role, sql.Literal(password))
        )
        cur.execute(sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {}").format(role))
        cur.execute(sql.SQL("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {}").format(role))
        cur.execute(sql.SQL("REVOKE CREATE ON SCHEMA public FROM {}").format(role))
        cur.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(database, role))
        cur.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role))
        cur.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(table, role))
        parts: list[sql.Composable] = []
        for field in RESULT_FIELDS:
            if parts:
                parts.append(sql.SQL(", "))
            column = SandboxRun._meta.get_field(field).column  # type: ignore[union-attr]
            parts.append(sql.Identifier(str(column)))
        columns = sql.Composed(parts)
        cur.execute(sql.SQL("GRANT UPDATE ({}) ON {} TO {}").format(columns, table, role))
    if not raw.autocommit:
        raw.commit()


class Command(BaseCommand):
    help = "Create/update the sandbox worker's restricted database role (SELECT/UPDATE on runs)."

    def handle(self, *args: Any, **options: Any) -> None:
        name = str(settings.SANDBOX_DB_USER)
        password = str(settings.SANDBOX_DB_PASSWORD)
        if not password:
            raise CommandError("SANDBOX_DB_PASSWORD is not set (run `make env`)")
        apply_role(name, password)
        self.stdout.write(
            f"role {name}: SELECT + result-column UPDATE on {SandboxRun._meta.db_table}"
        )
