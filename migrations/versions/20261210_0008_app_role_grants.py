"""grant the application database role data rights only

Migration 0007 made audit_events append-only with triggers, but the owner can DISABLE TRIGGER. In
production the app therefore connects as a separate role, `pt_app`, that owns nothing: it can read
and write rows, and on audit_events only read and insert. Migrations run as the owner role
(`pt_owner`), which the app never uses (deploy/db-init/10-roles.sh creates both roles).

Does nothing on SQLite, and on PostgreSQL does nothing when the `pt_app` role does not exist (a
developer database where one account does everything).

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-10 00:00:00+00:00
"""

from alembic import op
import sqlalchemy as sa


revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

APP_ROLE = "pt_app"

POSTGRES_UP = [
    f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {APP_ROLE}",
    f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {APP_ROLE}",
    # The history can be read and added to, never changed or emptied. The schema version is the owner's;
    # the app only reads it (the deep health check compares it with the code's migration head).
    f"REVOKE ALL ON audit_events FROM {APP_ROLE}",
    f"GRANT SELECT, INSERT ON audit_events TO {APP_ROLE}",
    f"REVOKE ALL ON alembic_version FROM {APP_ROLE}",
    f"GRANT SELECT ON alembic_version TO {APP_ROLE}",
    # Tables and sequences that later migrations create get the same data rights.
    f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {APP_ROLE}",
    f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO {APP_ROLE}",
]
POSTGRES_DOWN = [
    f"ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM {APP_ROLE}",
    f"ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM {APP_ROLE}",
    f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {APP_ROLE}",
    f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {APP_ROLE}",
]


def _run(statements: list[str]) -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if not bind.execute(sa.text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": APP_ROLE}).scalar():
        return
    for stmt in statements:
        bind.execute(sa.text(stmt))


def upgrade() -> None:
    _run(POSTGRES_UP)


def downgrade() -> None:
    _run(POSTGRES_DOWN)
