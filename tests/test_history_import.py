"""PR Log history import and 'start from an Excel PR form'. Fixtures use the same layout as the
real PRLog.xlsx and PR Request Form, with made-up people and values."""

from __future__ import annotations

import csv
import io
import re
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from openpyxl import Workbook
from sqlalchemy import func, select

from app import history_import as hi
from app import workflow as wf
from app.importer import ImportFileError, read_table
from app.models import Account, Project, PurchaseRequest, RequestStatus, User, Vendor
from tests.conftest import csrf_of, login

HEADER = [
    "PR NO.",
    "PR DATE",
    "REQUESTOR (LAST NAME, FIRST NAME)",
    "PR TOTAL",
    "PO NO.",
    "FINAL ORDER AMOUNT",
    "DIFFERENCE (BETWEEN PR AND FINAL ORDER AMOUNT)",
    "VENDOR",
    "BUSINESS SIZE CLASSIFICATION (LB/SB/SDB/WOSB/HZ/\nVO/SDVO)",
    "DESCRIPTION",
    "PROGRAM NAME",
    "PROJECT NO.",
    "ACCOUNT NO.",
    "ORDER RECEIVED DATE(S)",
    "STATUS/NOTES",
    "METHOD ORDERED BY",
    "CONFIRMATION NO.",
    "PROCESSED BY (PROCUREMENT REP LAST NAME)",
]
ROWS = [
    [
        "001-27",
        "2026-07-02 00:00:00",
        "Requestor, Riley",
        "500",
        "",
        "500",
        "0",
        "Example Council",
        "LB",
        "Sponsorship",
        "",
        "",
        "9000-600-500",
        "2026-07-06 00:00:00",
        "7/6/26: Invoice received.",
        "With Payment",
        "",
        "Finance",
    ],
    [
        "002-27",
        "2026-07-06 00:00:00",
        "Newperson, Alex",
        "72528",
        "PO-77",
        "76232.95",
        "3704.95",
        "Framework",
        "SB",
        "16 Framework Laptops",
        "SDA - COMSO",
        "240010.00.3001.AF.00",
        "5000-300-100",
        "",
        "9/25/26: Ordered.",
        "PO Form",
        "C-1",
        "Buyer",
    ],
    [
        "003-27",
        "8/1/26",
        "Requestor, Riley",
        "120.50",
        "",
        "",
        "",
        "",
        "",
        "Toner",
        "",
        "",
        "8050-300-300",
        "",
        "",
        "",
        "",
        "",
    ],
    ["003-27", "8/1/26", "Requestor, Riley", "1", "", "", "", "", "", "Dup", "", "", "", "", "", "", "", ""],
    ["", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", ""],
]


def log_rows():
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(HEADER)
    w.writerows(ROWS)
    return read_table("PRLog.csv", buf.getvalue().encode())


def test_preview_matches_and_flags(db):
    plan = hi.plan_pr_log(db, log_rows())
    by = {c.number: c for c in plan.changes}
    assert plan.count("add") == 3 and plan.count("skip") == 1
    assert "Duplicate" in " ".join(by["003-27"].details) or any(c.action == "skip" for c in plan.changes)
    d2 = " ".join(by["002-27"].details)
    assert "placeholder" in d2 and "INACTIVE" in d2 and d2.startswith("ordered")
    assert by["001-27"].details[0].startswith("closed")
    assert db.scalar(select(PurchaseRequest)) is None, "preview writes nothing"


def test_apply_creates_history(db, users):
    plan = hi.apply_pr_log(db, log_rows(), users["buyer"], "PRLog.csv")
    assert plan.count("add") == 3
    r1 = db.scalar(select(PurchaseRequest).where(PurchaseRequest.pr_number == "001-27"))
    assert r1.status == RequestStatus.CLOSED and r1.requestor == users["requestor"] and r1.buyer == users["finance"]
    assert r1.total == Decimal("500.00") and r1.receipts and r1.notes[0].body.startswith("[PR Log]")
    assert r1.events[0].action == "imported" and r1.events[0].details["row"]["PR NO."] == "001-27"
    r2 = db.scalar(select(PurchaseRequest).where(PurchaseRequest.pr_number == "002-27"))
    assert r2.status == RequestStatus.ORDERED and r2.final_order_amount == Decimal("76232.95")
    assert r2.cost_type.value == "direct" and not r2.project.is_active and r2.project.program_name == "SDA - COMSO"
    assert r2.requestor.email.endswith("@imported.invalid") and not r2.requestor.is_active
    assert db.scalar(select(Vendor).where(Vendor.name == "Framework")).business_size == "SB"
    assert not db.scalar(select(Account).where(Account.number == "9000-600-500")).is_active
    r3 = db.scalar(select(PurchaseRequest).where(PurchaseRequest.pr_number == "003-27"))
    assert r3.status == RequestStatus.APPROVED and r3.submitted_at.date().isoformat() == "2026-08-01"


def test_reimport_skips_and_numbering_continues(db, users):
    hi.apply_pr_log(db, log_rows(), users["buyer"], "PRLog.csv")
    plan = hi.apply_pr_log(db, log_rows(), users["buyer"], "PRLog.csv")
    assert plan.count("add") == 0
    assert wf.next_pr_number(db, datetime(2026, 9, 1, tzinfo=UTC)) == "004-27"


def test_received_left_open_when_asked(db, users):
    hi.apply_pr_log(db, log_rows(), users["buyer"], "PRLog.csv", close_completed=False)
    r1 = db.scalar(select(PurchaseRequest).where(PurchaseRequest.pr_number == "001-27"))
    assert r1.status == RequestStatus.RECEIVED


def test_bad_header_fails_loudly(db):
    with pytest.raises(ImportFileError, match="PR Log header"):
        hi.plan_pr_log(db, [["a", "b"], ["1", "2"]])


def test_web_pr_log_import_and_placeholder_email(client, db, users):
    login(client, users["buyer"])
    csrf = csrf_of(client.get("/admin/import").text)
    buf = io.StringIO()
    csv.writer(buf).writerows([HEADER, *ROWS])
    r = client.post(
        "/admin/import/preview",
        data={"csrf_token": csrf, "kind": "pr_log", "close_completed": "on"},
        files={"file": ("PRLog.csv", buf.getvalue().encode(), "text/csv")},
    )
    assert r.status_code == 200 and "Apply these changes" in r.text
    token = re.search(r'name="token" value="([0-9a-f]+)"', r.text).group(1)
    client.post("/admin/import/apply", data={"csrf_token": csrf, "token": token})
    db.expire_all()
    assert len(db.scalars(select(PurchaseRequest)).all()) == 3
    ph = db.scalar(select(User).where(User.email.like("%@imported.invalid")))
    client.post(
        "/admin/users",
        data={
            "csrf_token": csrf,
            "id": ph.id,
            "display_name": ph.display_name,
            "email": "alex.newperson@example.com",
            "is_active": "on",
        },
    )
    db.expire_all()
    assert db.get(User, ph.id).email == "alex.newperson@example.com"
    # Admin edit of an imported record isn't blocked by fields that didn't exist in the PR Log.
    req = db.scalar(select(PurchaseRequest).where(PurchaseRequest.pr_number == "003-27"))
    page = client.get(f"/requests/{req.id}").text
    assert "recorded outside the tracker" in page


# ------------------------------------------------------------------ old Excel PR form


def pr_form_xlsx(db) -> bytes:
    acct = db.scalar(select(Account).where(Account.number == "7150-500-510"))
    wb = Workbook()
    ws = wb.active
    ws.title = "PR Request Form"
    ws["A1"] = "Procurement Requisition (PR)"
    hdr = [
        "2. Item No.",
        "3.\nItem Description",
        "4. \nModel No./Mfg Part No.",
        "5.\nVendor/Subcontractor",
        "6. \nDeliver To POC ",
        "7. \nDeliver To Address:",
        "8. \nTechnical POC",
        "9.\nIndirect Account Number",
        "10. \nProject Number",
        "11.\nDirect Acount Number",
        "12. \nQty",
        "13. \nUnit Price",
        "14. \nLine Total",
    ]
    for i, h in enumerate(hdr):
        ws.cell(row=7, column=i + 1, value=h)
    ws.append(
        [
            1,
            "Adobe Pro License",
            "Adobe Pro",
            "Insight",
            "Riley Requestor",
            "CO Springs Facility (COS)",
            "Riley Requestor",
            f"{acct.name} - {acct.number} (Remote)",
            None,
            None,
            2,
            31.15,
            62.3,
        ]
    )
    ws.append([2, "USB-C dock", "", "Insight", "", "", "", "", None, None, 1, 120, 120])
    for i in range(3, 11):
        ws.append([i, 0])
    ws["I18"], ws["M18"] = "15. Subtotal:", 182.3
    ws["I19"], ws["M19"] = "16. Shipping/Freight, if Applicable:", 9.5
    ws["I20"], ws["M20"] = "17. Sales Tax, if Applicable and Known:", 0
    ws["A23"] = "19. Special Instructions/Other Information Needed for Processing"
    ws["A24"] = "Licenses for two analysts."
    sd = wb.create_sheet("Supporting Detail")
    sd.append(["Item No.", "Item Description", "Snippit", "URL", "Comments"])
    sd.append([1, "Adobe Pro License", None, "https://example.com/adobe", "Annual renewal"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_draft_from_pr_form(db, users):
    req, notes = hi.draft_from_pr_form(db, pr_form_xlsx(db), "PR form.xlsx", users["requestor"])
    assert req.status == RequestStatus.DRAFT and [li.description for li in req.lines] == [
        "Adobe Pro License",
        "USB-C dock",
    ]
    assert req.account.number == "7150-500-510" and req.cost_type.value == "indirect"
    assert req.location.name.startswith("CO Springs") and req.shipping == Decimal("9.50")
    assert req.special_instructions == "Licenses for two analysts."
    assert req.lines[0].url == "https://example.com/adobe" and req.lines[0].notes == "Annual renewal"
    assert req.total == Decimal("191.80") and any("need-by" in n for n in notes)


def test_pr_form_upload_web(client, db, users):
    csrf = login(client, users["requestor"])
    r = client.post(
        "/requests/import-form",
        data={"csrf_token": csrf},
        files={"file": ("PR form.xlsx", pr_form_xlsx(db), "application/octet-stream")},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"].endswith("/edit")
    with pytest.raises(ImportFileError, match="PR Request Form"):
        wb = Workbook()
        buf = io.BytesIO()
        wb.save(buf)
        hi.draft_from_pr_form(db, buf.getvalue(), "x.xlsx", users["requestor"])
    assert db.scalar(select(Project)) is not None


def test_ambiguous_buyer_goes_to_note(db, users):
    hi.apply_pr_log(db, log_rows(), users["finance"], "PRLog.csv")
    r2 = db.scalar(select(PurchaseRequest).where(PurchaseRequest.pr_number == "002-27"))
    assert r2.buyer is None and "Processed by: Buyer" in r2.notes[0].body  # two admins named Buyer


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40


def _with_picture_and_hyperlink(xlsx: bytes) -> bytes:
    """Add what Excel writes when a picture is pasted on the Supporting Detail sheet (item 1's row),
    and make item 2's link a hyperlink behind plain text, as in the real form."""
    import zipfile

    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(xlsx))
    sd = wb["Supporting Detail"]
    sd.append([2, "USB-C dock", None, "Dock product page", ""])
    sd["D3"].hyperlink = "https://example.com/dock?ref=1"
    buf = io.BytesIO()
    wb.save(buf)
    src = zipfile.ZipFile(io.BytesIO(buf.getvalue()))
    sheet = "xl/worksheets/sheet2.xml"
    rels = sheet.replace("worksheets/", "worksheets/_rels/") + ".rels"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == rels:  # the hyperlink's rels already exist: add the drawing to them
                data = data.replace(
                    b"</Relationships>",
                    b'<Relationship Id="rIdPic" Type="http://schemas.'
                    b'openxmlformats.org/officeDocument/2006/relationships/drawing" '
                    b'Target="../drawings/drawing1.xml"/></Relationships>',
                )
            z.writestr(item, data)
        z.writestr(
            "xl/drawings/drawing1.xml",
            (
                '<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                "<xdr:oneCellAnchor><xdr:from><xdr:col>2</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>1</xdr:row>"
                '<xdr:rowOff>0</xdr:rowOff></xdr:from><xdr:ext cx="1" cy="1"/><xdr:pic><xdr:blipFill>'
                '<a:blip r:embed="rId1"/></xdr:blipFill></xdr:pic><xdr:clientData/></xdr:oneCellAnchor></xdr:wsDr>'
            ),
        )
        z.writestr(
            "xl/drawings/_rels/drawing1.xml.rels",
            (
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
                'image" Target="../media/image1.png"/></Relationships>'
            ),
        )
        z.writestr("xl/media/image1.png", PNG)
    return out.getvalue()


def test_pr_form_keeps_original_pictures_and_hyperlinks(db, users):
    data = _with_picture_and_hyperlink(pr_form_xlsx(db))
    req, notes = hi.draft_from_pr_form(db, data, "PR form.xlsx", users["requestor"])
    db.flush()
    db.refresh(req)
    assert req.lines[1].url == "https://example.com/dock?ref=1", "hyperlink target, not the link text"
    by_cat = {(a.category, a.line_item_id) for a in req.attachments}
    assert ("Excel PR form", None) in by_cat, "the original form is kept with the request"
    photos = [a for a in req.attachments if a.category == "Photo"]
    assert [(p.line_item_id, p.filename) for p in photos] == [(req.lines[0].id, "item-1-picture-1.png")]
    assert any("picture" in n for n in notes)


def test_pr_form_with_hostile_xml_is_refused(db, users):
    """An entity-expansion trick inside the workbook is refused (openpyxl parses through defusedxml),
    with a message the user can act on, and nothing is created."""
    import zipfile

    data = _with_picture_and_hyperlink(pr_form_xlsx(db))
    src = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for item in src.infolist():
            body = src.read(item.filename)
            if item.filename == "xl/worksheets/sheet2.xml":
                body = body.replace(b"<worksheet", b'<!DOCTYPE x [<!ENTITY a "aaaa">]><worksheet', 1)
            z.writestr(item, body)
    with pytest.raises(ImportFileError, match="Can't open the Excel file"):
        hi.draft_from_pr_form(db, out.getvalue(), "PR form.xlsx", users["requestor"])
    from app.models import PurchaseRequest

    assert db.scalar(select(PurchaseRequest)) is None


def _form_with_n_pictures(db, n: int, size: int = 40) -> bytes:
    """The PR form fixture with n copies of a picture on item 1's row of the Supporting Detail sheet."""
    import zipfile

    base = _with_picture_and_hyperlink(pr_form_xlsx(db))
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(base)) as src, zipfile.ZipFile(out, "w") as z:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "xl/drawings/drawing1.xml":
                anchor = data[data.index(b"<xdr:oneCellAnchor>") : data.index(b"</xdr:wsDr>")]
                data = data.replace(anchor, anchor * n)
            if item.filename == "xl/media/image1.png":
                data = PNG[:8] + b"\x00" * size
            z.writestr(item, data)
    return out.getvalue()


def test_REQ_002_picture_count_cap_refuses_the_form(db, users, monkeypatch):
    """Requirement REQ-002: a form with more pictures than the cap is refused and nothing is created."""
    monkeypatch.setattr(hi, "MAX_FORM_PICTURES", 2)
    before = db.scalar(select(func.count()).select_from(PurchaseRequest))
    with pytest.raises(ImportFileError, match="too many or too large pictures"):
        hi.draft_from_pr_form(db, _form_with_n_pictures(db, 3), "PR form.xlsx", users["requestor"])
    assert db.scalar(select(func.count()).select_from(PurchaseRequest)) == before


def test_REQ_002_picture_total_bytes_cap_refuses_the_form(db, users, monkeypatch):
    """Requirement REQ-002: total picture bytes are capped, not just each picture."""
    monkeypatch.setattr(hi, "MAX_FORM_PICTURE_TOTAL_BYTES", 100)
    with pytest.raises(ImportFileError, match="too many or too large pictures"):
        hi.draft_from_pr_form(db, _form_with_n_pictures(db, 3, size=60), "PR form.xlsx", users["requestor"])


def test_REQ_002_pictures_within_caps_are_kept(db, users):
    """Requirement REQ-002: the caps do not affect a normal form."""
    _req, notes = hi.draft_from_pr_form(db, _form_with_n_pictures(db, 2), "PR form.xlsx", users["requestor"])
    assert any("2 item picture" in n for n in notes)


def test_REQ_002_oversize_upload_refused_before_parsing(db, users, monkeypatch):
    """Requirement REQ-002: a file over the upload limit is refused by the form and PR Log readers."""
    from app.config import get_settings

    monkeypatch.setenv("PT_UPLOAD_MAX_BYTES", "1000")
    get_settings.cache_clear()
    big = pr_form_xlsx(db)
    assert len(big) > 1000
    with pytest.raises(ImportFileError, match="upload limit"):
        hi.draft_from_pr_form(db, big, "PR form.xlsx", users["requestor"])
    with pytest.raises(ImportFileError, match="upload limit"):
        hi.read_pr_log("PRLog.xlsx", big)
    get_settings.cache_clear()


def test_REQ_002_zip_bomb_refused(db, users, monkeypatch):
    """Requirement REQ-002: a small file that expands past the unpacked cap is refused."""
    monkeypatch.setattr(hi, "MAX_UNPACKED_BYTES", 500)
    with pytest.raises(ImportFileError, match="expands to more data"):
        hi.draft_from_pr_form(db, pr_form_xlsx(db), "PR form.xlsx", users["requestor"])


def test_REQ_002_web_upload_over_limit_is_a_clear_message(client, db, users, monkeypatch):
    """Requirement REQ-002: the route refuses an oversize file with a message and creates no draft."""
    from app.config import get_settings

    monkeypatch.setenv("PT_UPLOAD_MAX_BYTES", "1000")
    get_settings.cache_clear()
    csrf = login(client, users["requestor"])
    r = client.post(
        "/requests/import-form",
        data={"csrf_token": csrf},
        files={"file": ("PR form.xlsx", pr_form_xlsx(db), "application/octet-stream")},
        follow_redirects=True,
    )
    assert "upload limit" in r.text
    assert db.scalar(select(func.count()).select_from(PurchaseRequest)) == 0
    get_settings.cache_clear()


def test_REQ_002_web_upload_without_file_and_import_route_is_not_async():
    """Requirement REQ-002: the blocking parse must not run on the event loop."""
    import inspect

    from app.web.requests import import_form

    assert not inspect.iscoroutinefunction(import_form)
