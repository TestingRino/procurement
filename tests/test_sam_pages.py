"""Vendor register pages (REQ-025): results on the vendor list, check now, history, evidence, settings."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select

from app import workflow as wf
from app.config import get_settings
from app.models import Vendor, VendorCheck
from tests.conftest import csrf_of, login


def demo_mode(monkeypatch):
    monkeypatch.setenv("PT_SAM_DEMO", "true")
    get_settings.cache_clear()


def add(db, name, **kw):
    v = Vendor(name=name, **kw)
    db.add(v)
    db.commit()
    return v


def test_REQ_025_check_now_records_and_shows_the_history(client, db, users, monkeypatch):
    demo_mode(monkeypatch)
    v = add(db, "Summit Electronics", uei="DEMO00000004")
    login(client, users["buyer"])
    page = client.get("/admin/vendors").text
    assert "DEMO" in page and f"/admin/vendors/{v.id}/sam-check" in page
    r = client.post(f"/admin/vendors/{v.id}/sam-check", data={"csrf_token": csrf_of(page)}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/admin/vendors/{v.id}"
    history = client.get(f"/admin/vendors/{v.id}").text
    assert "Flag" in history and "active exclusion" in history and "Bailey Buyer" in history
    check = db.scalar(select(VendorCheck).where(VendorCheck.vendor_id == v.id))
    f = client.get(f"/admin/vendors/{v.id}/checks/{check.id}/files/0")
    assert f.status_code == 200 and f.headers["content-disposition"].startswith("attachment")
    assert b'"ueiSAM": "DEMO00000004"' in f.content
    assert client.get(f"/admin/vendors/{v.id}/checks/{check.id}/files/9").status_code == 404
    assert client.get(f"/admin/vendors/{v.id + 1}/checks/{check.id}/files/0").status_code == 404


def test_REQ_025_without_a_key_the_page_says_checks_are_off(client, db, users, monkeypatch):
    monkeypatch.delenv("PT_SAM_API_KEY", raising=False)
    monkeypatch.delenv("PT_SAM_DEMO", raising=False)
    get_settings.cache_clear()
    v = add(db, "Acme")
    login(client, users["buyer"])
    page = client.get("/admin/vendors").text
    assert "Automatic SAM.gov checks are off" in page and f"/admin/vendors/{v.id}/sam-check" not in page
    r = client.post(f"/admin/vendors/{v.id}/sam-check", data={"csrf_token": csrf_of(page)})
    assert "API key" in r.text


def test_REQ_025_filter_by_result_and_due(client, db, users):
    add(db, "Flagged Co", sam_result="Flag", sam_checked_on=wf.today())
    add(db, "Clear Co", sam_result="Clear", sam_checked_on=wf.today())
    add(db, "Old Co", sam_result="Clear", sam_checked_on=wf.today() - timedelta(days=40))
    login(client, users["buyer"])
    flagged = client.get("/admin/vendors?show=flag").text
    assert "Flagged Co" in flagged and "Clear Co" not in flagged
    due = client.get("/admin/vendors?show=due").text
    assert "Old Co" in due and "Clear Co" not in due and "Flagged Co" not in due


def test_REQ_025_settings_saved_and_validated(client, db, users):
    login(client, users["buyer"])
    token = csrf_of(client.get("/admin/vendors").text)
    client.post(
        "/admin/vendors/sam-settings",
        data={"csrf_token": token, "warn_days": "45", "recheck_days": "20", "daily_limit": "100"},
    )
    s = wf.get_app_settings(db)
    db.refresh(s)
    assert (s.sam_expiry_warn_days, s.sam_recheck_days, s.sam_daily_check_limit) == (45, 20, 100)
    r = client.post(
        "/admin/vendors/sam-settings",
        data={"csrf_token": token, "warn_days": "45", "recheck_days": "0", "daily_limit": "100"},
    )
    assert "re-check age 1" in r.text
    db.refresh(s)
    assert s.sam_recheck_days == 20


def test_REQ_025_requestors_cannot_see_the_register(client, db, users):
    v = add(db, "Acme")
    login(client, users["requestor"])
    assert client.get(f"/admin/vendors/{v.id}").status_code == 403


def test_REQ_027_export_has_the_vendor_register(db, users, monkeypatch):
    import io

    from openpyxl import load_workbook

    from app.logs import build_workbook
    from app.sam import register

    demo_mode(monkeypatch)
    v = add(db, "Summit Electronics", uei="DEMO00000004")
    register.run_check(db, v, users["buyer"])
    db.commit()
    ws = load_workbook(io.BytesIO(build_workbook(db)))["Vendor register"]
    row = next(r for r in ws.iter_rows(min_row=3, values_only=True) if r[0] == "Summit Electronics")
    assert row[5] == "Flag" and "exclusion" in row[6] and row[9] == "Yes" and row[10] == 1


def test_REQ_027_file_check_covers_vendor_evidence(db, users, monkeypatch):
    from app.sam import register
    from app.storage import path_for, verify_attachments

    demo_mode(monkeypatch)
    v = add(db, "Cedar Ridge", uei="DEMO00000001")
    check = register.run_check(db, v, users["buyer"])
    db.commit()
    checked, problems, orphans = verify_attachments(db)
    assert (checked, problems, orphans) == (3, [], [])
    path_for(check.evidence[0]["key"]).write_bytes(b"{}")
    _, problems, _ = verify_attachments(db)
    assert len(problems) == 1 and f"SAM.gov check {check.id} 'entity.json'" in problems[0]


def _save_vendor(client, v, **over):
    data = {
        "csrf_token": csrf_of(client.get("/admin/vendors").text),
        "id": v.id,
        "name": v.name,
        "uei": v.uei or "",
        "cage": v.cage or "",
        "business_size": "SB",
        "notes": "",
        "is_active": "on",
    }
    data.update(over)
    r = client.post("/admin/vendors", data=data, follow_redirects=False)
    assert r.status_code == 303


def test_REQ_023_changing_what_the_vendor_is_looked_up_by_clears_its_result(client, db, users, monkeypatch):
    """Requirement REQ-023: a SAM.gov result belongs to the identifiers it was looked up by. Changing the UEI or
    CAGE (or the name of a vendor without either) clears the result, its reasons and the check date, so the vendor
    is checked again before anyone orders from it; other edits keep them."""
    demo_mode(monkeypatch)
    v = add(db, "Cedar Ridge Machining", uei="DEMO00000001", business_size="SB")
    by_name = add(db, "Nonesuch Supply", business_size="SB")  # not in SAM.gov, so it stays name-only
    login(client, users["buyer"])
    for x in (v, by_name):
        client.post(f"/admin/vendors/{x.id}/sam-check", data={"csrf_token": csrf_of(client.get("/admin/vendors").text)})
        db.refresh(x)
        assert x.sam_result
    assert v.sam_result == "Clear" and v.sam_checked_on is not None

    _save_vendor(client, v, notes="new sales contact")
    db.refresh(v)
    assert v.sam_result == "Clear" and v.sam_checked_on is not None

    _save_vendor(client, v, uei="DEMO00000004")
    db.refresh(v)
    assert (v.sam_result, v.sam_reasons, v.sam_checked_on) == ("", "", None)

    _save_vendor(client, by_name, name="Nonesuch Supply Co")
    db.refresh(by_name)
    assert by_name.sam_result == "" and by_name.sam_checked_on is None
