"""The app connects as a data-only database role, so it cannot switch off the audit-history triggers."""

from __future__ import annotations

import importlib.util
from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy import text

from tests.conftest import requires_postgres
from tests.test_production_readiness import ROOT, compose_services


def _migration_0008():
    path = next((ROOT / "migrations" / "versions").glob("*_0008_app_role_grants.py"))
    spec = importlib.util.spec_from_file_location("migration_0008", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_REQ_007_app_and_mailer_connect_as_the_data_only_role_and_only_migrate_owns():
    """Requirement REQ-007: app and mailer use pt_app and never see the owner password; the one-shot
    migrate service uses pt_owner; the app starts only after migrate finished."""
    services = compose_services()
    for name in ("app", "mailer"):
        assert "pt_app:" in services[name] and "db_owner_password" not in services[name], name
        assert "pt_owner" not in services[name] and "alembic" not in services[name], name
    assert "pt_owner:" in services["migrate"] and "alembic upgrade head" in services["migrate"]
    assert "db_password" not in services["migrate"].split("secrets:")[1].splitlines()[0]
    assert "service_completed_successfully" in services["app"]
    assert "POSTGRES_USER: pt_admin" in services["db"] and "db-init" in services["db"]


def test_REQ_007_role_init_script_creates_unprivileged_owner_and_app_roles():
    """Requirement REQ-007: the init script creates two non-superuser roles and moves ownership off the bootstrap user."""
    script = (ROOT / "deploy" / "db-init" / "10-roles.sh").read_text()
    assert "CREATE ROLE pt_owner LOGIN NOSUPERUSER" in script and "CREATE ROLE pt_app LOGIN NOSUPERUSER" in script
    assert "OWNER TO pt_owner" in script
    assert Path(ROOT / "deploy" / "db-init" / "10-roles.sh").stat().st_mode & 0o111


def test_REQ_007_grants_migration_is_a_no_op_on_sqlite(db):
    """Requirement REQ-007: migration 0008 changes nothing and does not fail on SQLite."""
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext

    module = _migration_0008()
    with db.get_bind().connect() as conn:
        if conn.dialect.name != "sqlite":
            pytest.skip("SQLite only")
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
            module.downgrade()


@contextmanager
def _as_app_role(db):
    """A connection acting as the app role after migration 0008's grants; undone afterwards."""
    module = _migration_0008()
    with db.get_bind().connect() as conn:
        created = not conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = 'pt_app'")).scalar()
        if created:
            conn.execute(text("CREATE ROLE pt_app NOLOGIN"))
        conn.execute(
            text("CREATE TABLE IF NOT EXISTS alembic_version (version_num varchar(32))")
        )  # create_all skips it
        for stmt in module.POSTGRES_UP:
            conn.execute(text(stmt))
        conn.commit()
        try:
            conn.execute(text("SET ROLE pt_app"))
            yield conn
        finally:
            conn.rollback()
            conn.execute(text("RESET ROLE"))
            for stmt in module.POSTGRES_DOWN:
                conn.execute(text(stmt))
            if created:
                conn.execute(text("DROP OWNED BY pt_app"))
                conn.execute(text("DROP ROLE pt_app"))
            conn.commit()


@requires_postgres
def test_REQ_007_app_role_has_data_rights_but_cannot_change_or_disable_audit_history(db):
    """Requirement REQ-007 (real PostgreSQL): after migration 0008's grants, a session acting as the app role can
    read and write rows and add audit events, but cannot update, delete, truncate or disable triggers on them."""
    from sqlalchemy.exc import ProgrammingError

    with _as_app_role(db) as conn:
        conn.execute(text("INSERT INTO audit_events (action, summary, details, at) VALUES ('t', 't', '{}', now())"))
        conn.execute(text("UPDATE users SET is_active = is_active"))
        for sql in (
            "UPDATE audit_events SET summary = 'x'",
            "DELETE FROM audit_events",
            "TRUNCATE audit_events",
            "ALTER TABLE audit_events DISABLE TRIGGER audit_events_no_change",
            "CREATE TABLE evil (id int)",
        ):
            with pytest.raises(ProgrammingError, match=r"permission denied|must be owner"):
                conn.execute(text(sql))
            conn.rollback()
            conn.execute(text("SET ROLE pt_app"))


@requires_postgres
def test_REQ_007_app_role_reads_but_cannot_change_the_schema_version(db):
    """Requirement REQ-007 (real PostgreSQL): the deep health check (and the mailer container's health check) reads
    the migration version as the app role, so the role can read `alembic_version` but not change it."""
    from sqlalchemy.exc import ProgrammingError

    with _as_app_role(db) as conn:
        conn.execute(text("SELECT version_num FROM alembic_version")).all()
        with pytest.raises(ProgrammingError, match="permission denied"):
            conn.execute(text("UPDATE alembic_version SET version_num = 'x'"))
