"""End-to-end through the HTTP layer with the development login."""

from __future__ import annotations

import re
from datetime import timedelta

from sqlalchemy import select

from app import workflow as wf
from app.models import Account, CostType, Location, Project, PurchaseCategory, PurchaseRequest, RequestStatus
from tests.conftest import login


def form_data(db, csrf, **over):
    acct = db.scalar(select(Account).where(Account.cost_type == CostType.DIRECT, Account.number != "OTHER"))
    data = {
        "csrf_token": csrf,
        "title": "16 laptops",
        "cost_type": "direct",
        "project_id": db.scalar(select(Project)).id,
        "direct_account_id": acct.id,
        "location_id": db.scalar(select(Location).where(Location.is_remote.is_(False))).id,
        "line_description": ["Laptop", ""],
        "line_part_number": ["FW-13", ""],
        "line_vendor": ["Framework", ""],
        "line_quantity": ["16", ""],
        "line_unit_price": ["4,533.00", ""],
        "line_url": ["https://example.com/x", ""],
        "line_notes": ["", ""],
        "line_unit_of_measure": ["EA", "EA"],
        "shipping": "",
        "sales_tax": "",
        "action": "submit",
        "need_by_date": (wf.today() + timedelta(days=30)).isoformat(),
        "category_id": db.scalar(select(PurchaseCategory).where(PurchaseCategory.name == "Equipment (non-IT)")).id,
        "competition_type": "competed",
        "quotes_received": "3",
    }
    data.update(over)
    return data


def web_submit(client, csrf, req_id, pick=0):
    """Submit through the "choose approvers" page, picking option `pick` for each group step."""
    page = client.get(f"/requests/{req_id}/submit")
    assert page.status_code == 200, page.text
    data = {"csrf_token": csrf, "action": "submit"}
    for name, body in re.findall(r'<select name="(step_\d+)"[^>]*>(.*?)</select>', page.text, re.S):
        data[name] = re.findall(r'<option value="(\d+)"', body)[pick]
    return client.post(f"/requests/{req_id}/submit", data=data, follow_redirects=False)


def test_requires_login(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_security_headers(client, users):
    login(client, users["requestor"])
    r = client.get("/")
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["cache-control"] == "no-store"


def test_post_without_csrf_is_refused(client, db, users):
    csrf = login(client, users["requestor"])
    data = form_data(db, csrf)
    data.pop("csrf_token")
    r = client.post("/requests/new", data=data)
    assert r.status_code == 403


def test_create_submit_approve_upload_flow(client, db, users):
    csrf = login(client, users["requestor"])
    r = client.post("/requests/new", data=form_data(db, csrf), follow_redirects=False)
    assert r.status_code == 303, r.text
    assert r.headers["location"].endswith("/submit"), "goes to the choose-approvers page"
    req_id = int(re.search(r"/requests/(\d+)", r.headers["location"]).group(1))
    assert web_submit(client, csrf, req_id).status_code == 303
    db.expire_all()
    req = db.get(PurchaseRequest, req_id)
    assert req.status == RequestStatus.IN_APPROVAL and req.pr_number is None
    assert str(req.total) == "72528.00"  # 16 x 4,533.00, same as PR 002-27 in the old log

    # Upload a quote.
    r = client.post(
        f"/requests/{req_id}/files",
        data={"csrf_token": csrf, "category": "Quote"},
        files={"file": ("quote.pdf", b"%PDF-1.4 test", "application/pdf")},
        follow_redirects=False,
    )
    assert r.status_code == 303
    page = client.get(f"/requests/{req_id}").text
    att_id = re.search(rf"/requests/{req_id}/files/(\d+)\"", page).group(1)
    dl = client.get(f"/requests/{req_id}/files/{att_id}")
    assert dl.content == b"%PDF-1.4 test"
    assert dl.headers["content-disposition"].startswith("attachment")

    # A disallowed file type is refused.
    client.post(
        f"/requests/{req_id}/files",
        data={"csrf_token": csrf, "category": "Other"},
        files={"file": ("evil.html", b"<script>", "text/html")},
    )
    db.expire_all()
    assert [a.filename for a in db.get(PurchaseRequest, req_id).attachments] == ["quote.pdf"]

    # Someone unrelated cannot see it.
    login(client, users["hr"])
    assert client.get(f"/requests/{req_id}").status_code == 404

    # The project lead approves from the web page.
    csrf = login(client, users["projlead"])
    assert "16 laptops" in client.get("/approvals").text
    step = db.get(PurchaseRequest, req_id).current_steps[0]
    r = client.post(
        f"/requests/{req_id}/steps/{step.id}/decide",
        data={"csrf_token": csrf, "decision": "approve", "comment": ""},
        follow_redirects=False,
    )
    assert r.status_code == 303
    db.expire_all()
    assert db.get(PurchaseRequest, req_id).current_steps[1].state.value == "pending"


def test_form_errors_keep_typed_values(client, db, users):
    csrf = login(client, users["requestor"])
    r = client.post("/requests/new", data=form_data(db, csrf, line_unit_price=["abc", ""], title="Keep me"))
    assert r.status_code == 422
    assert "is not a number" in r.text and 'value="Keep me"' in r.text
    assert db.scalar(select(PurchaseRequest)) is None


def test_requestor_cannot_open_admin(client, users):
    login(client, users["requestor"])
    assert client.get("/admin").status_code == 403


def test_admin_pages_render_and_export(client, db, users):
    csrf = login(client, users["requestor"])
    client.post("/requests/new", data=form_data(db, csrf, title="=HYPERLINK(evil)"))
    db.scalar(select(PurchaseRequest)).pr_number = "001-27"  # only PRs with a number are in the log
    db.commit()
    login(client, users["buyer"])
    for path in ("/admin", "/admin/routing", "/admin/reference", "/admin/users"):
        assert client.get(path).status_code == 200, path
    req = db.scalar(select(PurchaseRequest))
    assert client.get(f"/admin/requests/{req.id}/edit").status_code == 200
    csv_text = client.get("/admin/export/pr-log.csv").text
    assert csv_text.startswith("PR NO.,PR DATE")
    assert "'=HYPERLINK(evil)" in csv_text  # formula injection neutralised


def test_admin_edit_records_reason_and_changes(client, db, users):
    csrf = login(client, users["requestor"])
    client.post("/requests/new", data=form_data(db, csrf))
    req = db.scalar(select(PurchaseRequest))
    web_submit(client, csrf, req.id)
    csrf = login(client, users["buyer"])
    data = form_data(
        db,
        csrf,
        po_number="PO-778",
        vendor="Framework",
        business_size="SB",
        final_order_amount="76232.95",
        reason="Order placed",
    )
    r = client.post(f"/admin/requests/{req.id}/edit", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text
    db.expire_all()
    req = db.get(PurchaseRequest, req.id)
    assert req.po_number == "PO-778" and str(req.order_difference) == "3704.95"
    assert req.approval_round == 1, "same total: approvals not restarted"
    ev = [e for e in req.events if e.action == "admin_edit"][-1]
    assert ev.details["reason"] == "Order placed" and "po_number" in ev.details["changes"]


def test_production_refuses_dev_login(monkeypatch):
    import pytest

    from app.config import Settings

    with pytest.raises(ValueError, match="Refusing to start"):
        Settings(env="production", auth_mode="dev")


def test_new_form_has_no_none_text(client, users):
    login(client, users["requestor"])
    html = client.get("/requests/new").text
    assert ">None<" not in html and 'value="None"' not in html


def test_quantities_never_scientific():
    from decimal import Decimal

    from app.fmt import qty

    assert qty(Decimal("10.00")) == "10" and qty(Decimal("2.50")) == "2.5" and qty(Decimal("100")) == "100"


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def test_photo_per_line_and_lines_keep_identity_on_edit(client, db, users):
    csrf = login(client, users["requestor"])
    r = client.post("/requests/new", data=form_data(db, csrf, action="save"), follow_redirects=False)
    req_id = int(re.search(r"/requests/(\d+)", r.headers["location"]).group(1))
    db.expire_all()
    line_id = db.get(PurchaseRequest, req_id).lines[0].id

    # A real image uploads to the line and comes back to the line's anchor.
    r = client.post(
        f"/requests/{req_id}/files",
        data={"csrf_token": csrf, "category": "Photo", "line_item_id": line_id},
        files={"file": ("laptop.png", PNG, "image/png")},
        follow_redirects=False,
    )
    assert r.headers["location"] == f"/requests/{req_id}#line-{line_id}"
    page = client.get(f"/requests/{req_id}").text
    att_id = re.search(rf'<img src="/requests/{req_id}/files/(\d+)/image"', page).group(1)
    img = client.get(f"/requests/{req_id}/files/{att_id}/image")
    assert img.status_code == 200 and img.content == PNG
    assert img.headers["content-type"] == "image/png" and img.headers["content-disposition"].startswith("inline")
    assert "sandbox" in img.headers["content-security-policy"] and img.headers["x-content-type-options"] == "nosniff"

    # Something that only claims to be a photo is refused, whatever its name says.
    client.post(
        f"/requests/{req_id}/files",
        data={"csrf_token": csrf, "category": "Photo", "line_item_id": line_id},
        files={"file": ("fake.png", b"<svg onload=alert(1)>", "image/png")},
    )
    db.expire_all()
    assert [a.filename for a in db.get(PurchaseRequest, req_id).attachments] == ["laptop.png"]

    # Non-images never render inline, even through the image URL.
    client.post(
        f"/requests/{req_id}/files",
        data={"csrf_token": csrf, "category": "Quote"},
        files={"file": ("q.pdf", b"%PDF-1.4", "application/pdf")},
    )
    db.expire_all()
    pdf = next(a for a in db.get(PurchaseRequest, req_id).attachments if a.filename == "q.pdf")
    assert client.get(f"/requests/{req_id}/files/{pdf.id}/image").status_code == 404

    # Editing the draft keeps the line (and so its photo) and adds a new one.
    edit = form_data(
        db,
        csrf,
        action="save",
        line_id=[str(line_id), ""],
        line_description=["Laptop, 32 GB", "Dock"],
        line_quantity=["16", "16"],
        line_unit_price=["4,533.00", "250"],
        line_url=["", ""],
    )
    r = client.post(f"/requests/{req_id}/edit", data=edit, follow_redirects=False)
    assert r.status_code == 303, r.text
    db.expire_all()
    req = db.get(PurchaseRequest, req_id)
    assert [li.description for li in req.lines] == ["Laptop, 32 GB", "Dock"]
    assert req.lines[0].id == line_id
    photo = next(a for a in req.attachments if a.filename == "laptop.png")
    assert photo.line_item_id == line_id

    # Removing the line deletes it; the photo stays on the request.
    edit.update(
        line_id=[""],
        line_description=["Dock"],
        line_part_number=[""],
        line_vendor=[""],
        line_quantity=["16"],
        line_unit_price=["250"],
        line_url=[""],
        line_notes=[""],
        line_unit_of_measure=["EA"],
    )
    assert client.post(f"/requests/{req_id}/edit", data=edit, follow_redirects=False).status_code == 303
    db.expire_all()
    photo = next(a for a in db.get(PurchaseRequest, req_id).attachments if a.filename == "laptop.png")
    assert photo.line_item_id is None


def test_required_fields_are_marked_but_drafts_still_save(client, db, users):
    csrf = login(client, users["requestor"])
    page = client.get("/requests/new").text
    assert 'class="req-key"' in page
    for name in (
        "need_by_date",
        "category_id",
        "project_id",
        "direct_account_id",
        "indirect_account_id",
        "competition_type",
        "pop_start",
        "pop_end",
        "quotes_received",
        "sole_source_justification",
    ):
        tag = re.search(rf'<(?:input|select|textarea)[^>]*name="{name}"[^>]*>', page).group(0)
        # aria-required, not required: the browser must not block "Save draft".
        assert 'aria-required="true"' in tag and " required" not in tag, name
    # A draft with only a title and cost type saves.
    r = client.post(
        "/requests/new",
        data={"csrf_token": csrf, "title": "Chairs", "cost_type": "indirect", "action": "save"},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
