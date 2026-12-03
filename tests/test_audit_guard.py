"""The audit history is append-only at the database level (migration 0007). The test database gets the
same triggers (tests/conftest.py), so every test in the suite also proves the app never needs to change
or remove an audit row."""

from __future__ import annotations

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app import workflow as wf
from app.models import AuditEvent
from tests.conftest import audit_guard_migration, using_postgres
from tests.test_workflow import make_request


def make_event(db, users):
    req = make_request(db, users["requestor"])
    wf.audit(db, req, users["requestor"], "test_event", "original summary")
    db.commit()
    return db.scalar(select(AuditEvent).where(AuditEvent.action == "test_event"))


def test_adding_audit_events_still_works(db, users):
    ev = make_event(db, users)
    assert ev.summary == "original summary"


def test_audit_rows_cannot_be_changed_through_the_orm(db, users):
    ev = make_event(db, users)
    ev.summary = "tampered"
    with pytest.raises(DBAPIError, match="append-only"):
        db.commit()
    db.rollback()
    assert db.get(AuditEvent, ev.id).summary == "original summary"


def test_audit_rows_cannot_be_deleted_through_the_orm(db, users):
    ev = make_event(db, users)
    db.delete(ev)
    with pytest.raises(DBAPIError, match="append-only"):
        db.commit()
    db.rollback()
    assert db.get(AuditEvent, ev.id) is not None


@pytest.mark.parametrize("sql", ["UPDATE audit_events SET summary = 'x'", "DELETE FROM audit_events"])
def test_audit_rows_cannot_be_changed_with_plain_sql(db, users, sql):
    make_event(db, users)
    with pytest.raises(DBAPIError, match="append-only"):
        db.execute(text(sql))
    db.rollback()
    assert db.scalar(select(AuditEvent).where(AuditEvent.action == "test_event")) is not None


@pytest.mark.skipif(not using_postgres(), reason="TRUNCATE trigger is PostgreSQL-only")
def test_truncate_is_blocked_on_postgres(db, users):
    make_event(db, users)
    with pytest.raises(DBAPIError, match="append-only"):
        db.execute(text("TRUNCATE audit_events"))
    db.rollback()
    assert db.scalar(select(AuditEvent).where(AuditEvent.action == "test_event")) is not None


def test_the_migration_defines_a_guard_for_both_databases():
    m = audit_guard_migration()
    assert m.down_revision == "0006" and m.revision == "0007"
    assert m.POSTGRES_UP and m.POSTGRES_DOWN and m.SQLITE_UP and m.SQLITE_DOWN
    assert all("audit_events" in s for s in m.POSTGRES_UP[1:] + m.SQLITE_UP)
