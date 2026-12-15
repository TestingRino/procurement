"""The vendor register: running a SAM.gov check, what it records and how it updates the vendor."""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from app import workflow as wf
from app.config import get_settings
from app.models import AuditEvent, Vendor, VendorCheck
from app.sam import demo, register
from app.storage import path_for
from tests.conftest import requires_postgres
from tests.test_production_readiness import ROOT, compose_services

KEY = "SECRET-KEY-123"


def demo_source():
    return demo.getter(wf.today()), "demo", ""


def add_vendor(db, name, uei="", cage="", **kw):
    v = Vendor(name=name, uei=uei, cage=cage, **kw)
    db.add(v)
    db.flush()
    return v


def stored(entry: dict) -> bytes:
    return path_for(entry["key"]).read_bytes()


def test_REQ_022_check_records_result_reasons_and_evidence(db, users):
    v = add_vendor(db, "Harbor Point Logistics", uei="DEMO00000002")
    row = register.run_check(db, v, users["buyer"], demo_source())
    db.flush()
    assert (row.result, row.lookup_ok, row.source, row.checked_by_id) == ("Review", True, "demo", users["buyer"].id)
    assert any("expires in 18 days" in r for r in row.reasons)
    assert [e["name"] for e in row.evidence] == ["entity.json", "exclusions.json", "reps-and-certs.pdf"]
    for entry in row.evidence:
        data = stored(entry)
        assert (len(data), hashlib.sha256(data).hexdigest()) == (entry["size"], entry["sha256"])
    assert json.loads(stored(row.evidence[0]))["query"]["ueiSAM"] == "DEMO00000002"
    event = db.scalar(select(AuditEvent).where(AuditEvent.action == "vendor_sam_check"))
    assert event.details["vendor_id"] == v.id and event.details["result"] == "Review"


def test_REQ_022_api_key_is_never_stored(db, users):
    v = add_vendor(db, "Acme", uei="UEI000000001")

    def get(url, params):
        return 403, f'{{"error": "invalid key {KEY}"}}'.encode()

    row = register.run_check(db, v, users["buyer"], (get, "live", KEY))
    for entry in row.evidence:
        assert KEY.encode() not in stored(entry)
    assert KEY not in json.dumps(row.reasons) and KEY not in v.sam_reasons
    assert "[key removed]" in v.sam_reasons


def test_REQ_023_check_fills_blank_ids_and_records_expiry(db, users):
    v = add_vendor(db, "Northwind Fasteners", cage="9D003")
    register.run_check(db, v, users["buyer"], demo_source())
    assert v.uei == "DEMO00000003"
    assert v.sam_expires_on == wf.today() - timedelta(days=45)
    assert (v.sam_checked_on, v.sam_result) == (wf.today(), "Flag")


def test_REQ_023_listed_ids_are_kept_and_a_mismatch_needs_review(db, users):
    v = add_vendor(db, "Harbor Point Logistics", uei="DEMO00000002", cage="1ZZZZ")
    register.run_check(db, v, users["buyer"], demo_source())
    assert v.cage == "1ZZZZ" and v.sam_result == "Review" and "differs from SAM.gov CAGE 9D002" in v.sam_reasons


def test_REQ_023_exclusion_status_follows_sam_gov(db, users):
    summit = add_vendor(db, "Summit Electronics", uei="DEMO00000004")
    cedar = add_vendor(db, "Cedar Ridge", uei="DEMO00000001", sam_excluded=True)
    register.run_check(db, summit, users["buyer"], demo_source())
    register.run_check(db, cedar, users["buyer"], demo_source())
    assert (summit.sam_excluded, summit.sam_result) == (True, "Flag")
    assert (cedar.sam_excluded, cedar.sam_result) == (False, "Clear")


def test_REQ_023_name_only_match_leaves_exclusion_status_alone(db, users):
    v = add_vendor(db, "Granite Bay Supply", sam_excluded=False)
    register.run_check(db, v, users["buyer"], demo_source())
    assert v.sam_excluded is False and v.sam_result == "Review" and "name" in v.sam_reasons


def test_REQ_023_failed_lookup_does_not_count_as_checked(db, users):
    last = wf.today() - timedelta(days=40)
    v = add_vendor(db, "Acme", uei="UEI000000001", sam_checked_on=last)
    row = register.run_check(db, v, users["buyer"], (lambda url, params: (0, b"network down"), "live", ""))
    assert (row.lookup_ok, row.result, v.sam_checked_on) == (False, "Review", last)


def test_REQ_028_no_key_and_no_demo_refuses_with_a_message(db, monkeypatch):
    monkeypatch.delenv("PT_SAM_API_KEY", raising=False)
    monkeypatch.delenv("PT_SAM_DEMO", raising=False)
    get_settings.cache_clear()
    with pytest.raises(wf.WorkflowError, match="API key"):
        register.sam_source()


def test_REQ_028_demo_mode_answers_offline_and_labels_the_check(db, users, monkeypatch):
    monkeypatch.setenv("PT_SAM_DEMO", "true")
    get_settings.cache_clear()
    v = add_vendor(db, "Cedar Ridge", uei="DEMO00000001")
    row = register.run_check(db, v, users["buyer"])
    assert row.source == "demo" and json.loads(stored(row.evidence[0]))["source"] == "demo"
    assert b"DEMO" in stored(row.evidence[2])


def test_REQ_028_live_mode_uses_the_key_and_host_from_settings(db, monkeypatch):
    monkeypatch.setenv("PT_SAM_API_KEY", KEY)
    monkeypatch.setenv("PT_SAM_API_HOST", "api-alpha.sam.gov")
    get_settings.cache_clear()
    _, kind, key = register.sam_source()
    assert (kind, key, get_settings().sam_api_host) == ("live", KEY, "api-alpha.sam.gov")


def test_REQ_026_due_checks_follow_recheck_age_and_daily_limit(db, users):
    s = wf.get_app_settings(db)
    s.sam_recheck_days, s.sam_daily_check_limit = 25, 3
    add_vendor(db, "Fresh", uei="DEMO00000001", sam_checked_on=wf.today())
    add_vendor(db, "Inactive", uei="DEMO00000001", is_active=False)
    old = add_vendor(db, "Old", uei="DEMO00000001", sam_checked_on=wf.today() - timedelta(days=25))
    never = [add_vendor(db, f"Never {i}", uei="DEMO00000001") for i in range(3)]
    register.run_check(db, never[2], users["buyer"], demo_source())  # a manual check spends the limit too
    db.commit()
    done = register.run_due_checks(db, demo_source(), batch=5)
    assert [c.vendor_id for c in done] == [never[0].id, never[1].id]
    assert register.run_due_checks(db, demo_source()) == []
    assert old.sam_checked_on < wf.today() and all(c.checked_by_id is None for c in done)
    assert db.scalar(select(VendorCheck).where(VendorCheck.vendor_id == old.id)) is None


def test_REQ_026_due_checks_stop_at_the_first_failed_lookup(db):
    for i in range(3):
        add_vendor(db, f"Never {i}", uei=f"UEI00000000{i}")
    db.commit()
    done = register.run_due_checks(db, (lambda url, params: (503, b"down"), "live", ""), batch=5)
    assert len(done) == 1 and not done[0].lookup_ok, "an outage must not spend the day's limit"


def test_REQ_026_command_line_and_mail_loop(db, monkeypatch, capsys):
    from app import cli

    monkeypatch.setattr(cli, "SessionLocal", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)
    monkeypatch.delenv("PT_SAM_API_KEY", raising=False)
    monkeypatch.delenv("PT_SAM_DEMO", raising=False)
    get_settings.cache_clear()
    assert cli._sam_tick(db) == 3600, "not configured: the loop does nothing and looks again in an hour"
    monkeypatch.setenv("PT_SAM_DEMO", "true")
    get_settings.cache_clear()
    cedar = add_vendor(db, "Cedar Ridge", uei="DEMO00000001")
    db.commit()
    assert cli.main(["sam-check", "--vendor", str(cedar.id)]) == 0
    assert f"vendor {cedar.id}: Clear" in capsys.readouterr().out
    assert cli.main(["sam-check", "--vendor", "999999"]) == 2
    summit = add_vendor(db, "Summit", uei="DEMO00000004")
    db.commit()
    assert cli.main(["sam-check", "--due"]) == 1, "a result that is not Clear exits 1"
    assert f"vendor {summit.id}: Flag" in capsys.readouterr().out
    add_vendor(db, "Harbor Point", uei="DEMO00000002")
    db.commit()
    assert cli._sam_tick(db) == 0, "checks ran: look again on the next pass"
    assert cli._sam_tick(db) == 3600, "nothing due"


@requires_postgres
def test_REQ_022_app_role_cannot_change_or_remove_checks(db):
    """Real PostgreSQL: after migrations 0008 and 0009's grants, the app role reads and adds check rows only."""
    import importlib.util

    from sqlalchemy import text
    from sqlalchemy.exc import ProgrammingError

    from tests.test_db_roles import _migration_0008

    path = next((ROOT / "migrations" / "versions").glob("*_0009_sam_vendor_register.py"))
    spec = importlib.util.spec_from_file_location("migration_0009", path)
    m9 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m9)
    m8 = _migration_0008()
    with db.get_bind().connect() as conn:
        created = not conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = 'pt_app'")).scalar()
        if created:
            conn.execute(text("CREATE ROLE pt_app NOLOGIN"))
        conn.execute(text("CREATE TABLE IF NOT EXISTS alembic_version (version_num varchar(32))"))
        for stmt in m8.POSTGRES_UP + m9.POSTGRES_APP_ROLE:
            conn.execute(text(stmt))
        conn.commit()
        try:
            conn.execute(text("SET ROLE pt_app"))
            conn.execute(text("SELECT count(*) FROM vendor_checks"))
            for sql in (
                "UPDATE vendor_checks SET result = 'Clear'",
                "DELETE FROM vendor_checks",
                "TRUNCATE vendor_checks",
            ):
                with pytest.raises(ProgrammingError, match="permission denied"):
                    conn.execute(text(sql))
                conn.rollback()
                conn.execute(text("SET ROLE pt_app"))
        finally:
            conn.rollback()
            conn.execute(text("RESET ROLE"))
            for stmt in m8.POSTGRES_DOWN:
                conn.execute(text(stmt))
            if created:
                conn.execute(text("DROP OWNED BY pt_app"))
                conn.execute(text("DROP ROLE pt_app"))
            conn.commit()


def test_REQ_026_the_mail_worker_saves_check_evidence_where_the_app_reads_it():
    """Requirement REQ-026: the daily re-check runs in the mailer container and saves the SAM.gov evidence, so the
    mailer mounts the same uploads volume as the app; without it the files stayed inside the mailer container and
    the vendor's History could not open them."""
    services = compose_services()
    assert "uploads:/data/uploads" in services["app"]
    assert "uploads:/data/uploads" in services["mailer"]


def test_REQ_028_demo_vendors_are_in_the_demo_sam_data(db, monkeypatch):
    """Requirement REQ-028: in demo mode the example vendors from `demo-data` are found in the fictional SAM.gov
    records, so a staging register shows real-looking results (Clear, and Review for one expiring soon), not
    "no registration found" for every vendor."""
    from app.demo_data import create_demo_requests

    monkeypatch.setenv("PT_SAM_DEMO", "true")
    get_settings.cache_clear()
    create_demo_requests(db)
    results = {}
    for v in db.scalars(select(Vendor).where(Vendor.uei.like("DEMO%"))):
        check = register.run_check(db, v, None)
        results[v.name] = (check.result, check.reasons)
    assert len(results) == 4
    assert all("No SAM.gov registration found" not in " ".join(r) for _, r in results.values()), results
    assert sorted(res for res, _ in results.values()) == ["Clear", "Clear", "Clear", "Review"], results
