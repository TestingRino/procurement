"""Deltek import: column matching, preview vs apply, matching by number, never deleting."""

from __future__ import annotations

import io
import re

import pytest
from openpyxl import Workbook
from sqlalchemy import select

from app import importer
from app.models import Account, CostType, Project
from tests.conftest import csrf_of, login

# Looks like a Costpoint project export: title lines, then PROJ_ID-style headers.
COSTPOINT_CSV = """Project Master Report
Run date: 11/10/2026

PROJ_ID,PROJ_NAME,ACTIVE_FL,Top Level Project,PM Email
240010.00.0001.AA.00,SDA - STEC (renamed),Y,SDA,projlead@example.com
251001.1.000107AG.00,SADSR,N,SADSR,
260001.1.0001.00,New Contract Task 1,Y,NEWPROG,nobody@example.com
,Missing number row,Y,,
260001.1.0001.00,Duplicate,Y,,
"""


def rows(text: str) -> list[list[str]]:
    return importer.read_table("export.csv", text.encode())


def test_preview_does_not_write(db):
    plan = importer.plan_import(db, "projects", rows(COSTPOINT_CSV))
    by = {(c.action, c.number) for c in plan.changes}
    assert ("update", "240010.00.0001.AA.00") in by
    assert ("update", "251001.1.000107AG.00") in by  # becomes inactive
    assert ("add", "260001.1.0001.00") in by
    assert plan.count("skip") == 2  # missing number + duplicate
    assert plan.columns["number"] == "PROJ_ID" and plan.columns["program_name"] == "Top Level Project"
    assert db.scalar(select(Project).where(Project.number == "260001.1.0001.00")) is None


def test_apply_updates_in_place_and_sets_leads(db, users):
    before = db.scalar(select(Project).where(Project.number == "240010.00.0001.AA.00"))
    before_id = before.id
    before.project_lead = None
    db.flush()
    importer.apply_import(db, "projects", rows(COSTPOINT_CSV))
    p = db.scalar(select(Project).where(Project.number == "240010.00.0001.AA.00"))
    assert p.id == before_id, "matched by number, not recreated"
    assert p.name == "SDA - STEC (renamed)" and p.project_lead_id == users["projlead"].id
    assert db.scalar(select(Project).where(Project.number == "251001.1.000107AG.00")).is_active is False
    new = db.scalar(select(Project).where(Project.number == "260001.1.0001.00"))
    assert new.name == "New Contract Task 1" and new.program_name == "NEWPROG" and new.project_lead_id is None


def test_unknown_lead_email_is_reported(db):
    plan = importer.plan_import(db, "projects", rows(COSTPOINT_CSV))
    add = next(c for c in plan.changes if c.action == "add")
    assert any("not a user yet" in d for d in add.details)


def test_deactivate_missing_only_when_asked(db):
    small = "Project ID,Project Name\n240010.00.0001.AA.00,SDA - STEC\n"
    assert importer.plan_import(db, "projects", rows(small)).count("deactivate") == 0
    importer.apply_import(db, "projects", rows(small), deactivate_missing=True)
    active = db.scalars(select(Project).where(Project.is_active.is_(True))).all()
    assert [p.number for p in active] == ["240010.00.0001.AA.00"]
    assert len(db.scalars(select(Project)).all()) == 11, "nothing deleted"


def test_accounts_with_type_column_and_default(db):
    text = "ACCT_ID,ACCT_NAME,Cost Type\n5000-300-100,Direct Material,Direct\n7050-300-301,OH-A Postage,Indirect\n"
    importer.apply_import(db, "accounts", rows(text))
    a = db.scalar(select(Account).where(Account.number == "7050-300-301"))
    assert a.cost_type == CostType.INDIRECT
    with pytest.raises(importer.ImportFileError, match="Direct/Indirect"):
        importer.plan_import(db, "accounts", rows("Account ID,Account Name\n1,x\n"))
    plan = importer.plan_import(db, "accounts", rows("Account ID,Account Name\n5000-400-200,Lab Equip\n"),
                                default_cost_type=CostType.DIRECT)
    assert plan.count("add") == 1


def test_xlsx_and_numeric_cells(db):
    wb = Workbook()
    ws = wb.active
    ws.append(["Project Number", "Project Name", "Status"])
    ws.append([123456, "Numeric ID project", "Active"])
    buf = io.BytesIO()
    wb.save(buf)
    plan = importer.plan_import(db, "projects", importer.read_table("x.xlsx", buf.getvalue()))
    assert [(c.action, c.number) for c in plan.changes] == [("add", "123456")]


def test_bad_files_fail_loudly(db):
    with pytest.raises(importer.ImportFileError, match="header"):
        importer.plan_import(db, "projects", rows("foo,bar\n1,2\n"))
    with pytest.raises(importer.ImportFileError, match=r"\.csv or \.xlsx"):
        importer.read_table("export.pdf", b"%PDF")


def test_web_preview_then_apply_is_audited(client, db, users):
    login(client, users["buyer"])
    page = client.get("/admin/import")
    csrf = csrf_of(page.text)
    r = client.post("/admin/import/preview", data={"csrf_token": csrf, "kind": "projects"},
                    files={"file": ("costpoint.csv", COSTPOINT_CSV.encode(), "text/csv")})
    assert r.status_code == 200 and "Apply these changes" in r.text
    token = re.search(r'name="token" value="([0-9a-f]+)"', r.text).group(1)
    assert db.scalar(select(Project).where(Project.number == "260001.1.0001.00")) is None
    r = client.post("/admin/import/apply", data={"csrf_token": csrf, "token": token}, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert db.scalar(select(Project).where(Project.number == "260001.1.0001.00")) is not None
    from app.models import AuditEvent

    ev = db.scalar(select(AuditEvent).where(AuditEvent.action == "reference_imported"))
    assert ev.details["file"] == "costpoint.csv" and len(ev.details["sha256"]) == 64
    # The token is single-use.
    r = client.post("/admin/import/apply", data={"csrf_token": csrf, "token": token})
    assert "expired" in r.text


def test_requestor_cannot_import(client, users):
    login(client, users["requestor"])
    assert client.get("/admin/import").status_code == 403


def test_cli_preview_and_apply(db, tmp_path, capsys, monkeypatch):
    from app import cli
    from app import db as dbmod

    f = tmp_path / "export.csv"
    f.write_text(COSTPOINT_CSV)
    monkeypatch.setattr(dbmod, "SessionLocal", lambda: db)
    monkeypatch.setattr(cli, "SessionLocal", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)
    assert cli.main(["import-reference", "projects", str(f)]) == 1  # changes pending
    assert cli.main(["import-reference", "projects", str(f), "--apply"]) == 0
    assert cli.main(["import-reference", "projects", str(f)]) == 0  # now in sync
    assert "1 add" in capsys.readouterr().out


def test_costpoint_allow_charges_flag(db):
    text = "PROJ_ID,PROJ_NAME,ALLOW_CHARGES_FL\n240010.00.1001.AB.00,SDA - Fusion,N\n"
    importer.apply_import(db, "projects", rows(text))
    assert db.scalar(select(Project).where(Project.number == "240010.00.1001.AB.00")).is_active is False
