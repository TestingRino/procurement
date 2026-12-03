"""protect the audit history: no UPDATE, DELETE or TRUNCATE on audit_events

The app only ever adds audit rows, but nothing in the database stopped a stray SQL statement, a
mistaken maintenance script or a bug from changing or removing them. These triggers make the table
append-only at the database level.

This guards against mistakes and casual tampering. It is NOT a defence against someone who holds the
database owner's credentials: the owner can `ALTER TABLE audit_events DISABLE TRIGGER`. For that, run
the application with a database role that is not the table owner (docs/runbooks/operations.md).

The SQL is written out in full here, not imported from the app, so this migration always does exactly
what it did when it was written.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-03 00:00:00+00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None

MESSAGE = "audit_events is append-only: updating or deleting audit history is not allowed"

POSTGRES_UP = [
    f"""
    CREATE OR REPLACE FUNCTION audit_events_append_only() RETURNS trigger AS $$
    BEGIN
        RAISE EXCEPTION '{MESSAGE} (attempted %)', TG_OP USING ERRCODE = 'restrict_violation';
    END;
    $$ LANGUAGE plpgsql
    """,
    """
    CREATE TRIGGER audit_events_no_change BEFORE UPDATE OR DELETE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION audit_events_append_only()
    """,
    """
    CREATE TRIGGER audit_events_no_truncate BEFORE TRUNCATE ON audit_events
    FOR EACH STATEMENT EXECUTE FUNCTION audit_events_append_only()
    """,
]
POSTGRES_DOWN = [
    "DROP TRIGGER IF EXISTS audit_events_no_truncate ON audit_events",
    "DROP TRIGGER IF EXISTS audit_events_no_change ON audit_events",
    "DROP FUNCTION IF EXISTS audit_events_append_only()",
]
SQLITE_UP = [
    f"CREATE TRIGGER audit_events_no_update BEFORE UPDATE ON audit_events "
    f"BEGIN SELECT RAISE(ABORT, '{MESSAGE}'); END",
    f"CREATE TRIGGER audit_events_no_delete BEFORE DELETE ON audit_events "
    f"BEGIN SELECT RAISE(ABORT, '{MESSAGE}'); END",
]
SQLITE_DOWN = [
    "DROP TRIGGER IF EXISTS audit_events_no_delete",
    "DROP TRIGGER IF EXISTS audit_events_no_update",
]


def _run(statements: dict[str, list[str]]) -> None:
    bind = op.get_bind()
    for stmt in statements.get(bind.dialect.name, []):
        bind.execute(sa.text(stmt))


def upgrade() -> None:
    _run({"postgresql": POSTGRES_UP, "sqlite": SQLITE_UP})


def downgrade() -> None:
    _run({"postgresql": POSTGRES_DOWN, "sqlite": SQLITE_DOWN})
