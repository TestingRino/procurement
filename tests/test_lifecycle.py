"""Request → approval → order → receipt → invoice → closeout, plus the approval-stage controls."""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app import purchasing as pu
from app import workflow as wf
from app.models import (
    Account,
    ApprovalGroup,
    Attachment,
    CompetitionType,
    CostType,
    InvoiceStatus,
    PaymentMethod,
    Project,
    PurchaseCategory,
    Quote,
    RequestStatus,
    StepState,
    Vendor,
)
from tests.conftest import login
from tests.test_workflow import make_request

D = Decimal


def approve_all(db, req, users, who=("projlead", "proglead", "finance")):
    for name in who:
        step = next(s for s in req.current_steps if s.state == StepState.PENDING)
        wf.decide(db, req, step, users[name], "approve", "")


def vendor(db, **kw):
    kw.setdefault("sam_expires_on", date.today() + timedelta(days=300))
    v = Vendor(
        name=kw.pop("name", "Framework"), uei="ABCDEF123456", business_size="SB", sam_checked_on=date.today(), **kw
    )
    db.add(v)
    db.flush()
    return v


def attach(db, req, category, name="file.pdf"):
    import secrets

    from app.storage import path_for

    key = secrets.token_hex(16)
    path_for(key).parent.mkdir(parents=True, exist_ok=True)
    path_for(key).write_bytes(b"%PDF-1.4 test")
    db.add(
        Attachment(
            request_id=req.id,
            category=category,
            filename=name,
            content_type="application/pdf",
            size_bytes=13,
            sha256="0" * 64,
            storage_key=key,
            uploaded_by_id=req.requestor_id,
        )
    )
    db.flush()
    db.refresh(req)


def ready_to_order(db, req, v=None, amount=None):
    """Everything HR steps 6-14 need before ordering, filled in directly."""
    if not req.pr_number:
        req.pr_number = f"{req.id:03d}-27"
        req.accepted_at = wf.now()
    req.vendor_record = v or vendor(db)
    req.po_number = "2027-100"
    req.final_order_amount = D(amount) if amount else req.total
    req.payment_method = PaymentMethod.INVOICE
    req.flowdowns_confirmed = True
    req.price_reasonableness = "Three quotes compared."
    for c in ("SAM entity report", "SAM exclusions report", "Size and socio form", "RFQ"):
        attach(db, req, c)
    if pu.rfq_required(db, req):
        req.rfq_number, req.rfq_issued_on = "2027-001", date.today()
        req.quotes.append(Quote(vendor_name="Framework", amount=req.final_order_amount, selected=True))
        req.selection_confirmed_by = "Taylor Kelley"
    if pu.po_required(db, req):
        req.po_review_state = "approved"


def ordered_request(db, users, amount="100.00"):
    req = make_request(db, users["requestor"], amount=amount)
    wf.submit(db, req, users["requestor"])
    approve_all(db, req, users)
    ready_to_order(db, req)
    wf.set_status(db, req, users["buyer"], RequestStatus.ORDERED, "")
    return req


# ------------------------------------------------------------------ request stage


def test_sole_source_needs_justification_and_competed_needs_two_quotes(db, users):
    req = make_request(db, users["requestor"])
    req.competition_type = CompetitionType.SOLE_SOURCE
    with pytest.raises(wf.WorkflowError, match="justification"):
        wf.submit(db, req, users["requestor"])
    req.competition_type, req.quotes_received = CompetitionType.COMPETED, 1
    with pytest.raises(wf.WorkflowError, match="at least 2 quotes"):
        wf.submit(db, req, users["requestor"])


def test_services_need_period_of_performance(db, users):
    req = make_request(db, users["requestor"])
    req.is_services = True
    with pytest.raises(wf.WorkflowError, match="period of performance"):
        wf.submit(db, req, users["requestor"])


def test_direct_request_copies_contract_details_from_project(db, users):
    p = db.scalar(select(Project))
    p.prime_contract, p.dpas_rating, p.flowdown_clauses = "FA8750-20-C-0001", "DO-A7", "52.204-21"
    req = make_request(db, users["requestor"], project=p)
    wf.submit(db, req, users["requestor"])
    assert (req.prime_contract, req.dpas_rating, req.flowdown_clauses) == ("FA8750-20-C-0001", "DO-A7", "52.204-21")


def test_on_behalf_submitter_cannot_approve(db, users):
    req = make_request(db, users["requestor"])
    req.submitted_by = users["proglead"]  # Program Lead typed it in for Riley
    wf.submit(db, req, users["proglead"])
    pl_step = next(s for s in req.current_steps if s.label == "Program Lead")
    assert pl_step.state == StepState.UNASSIGNED
    ok, _ = wf.can_decide(req, req.current_steps[0], users["proglead"])
    assert not ok


# ------------------------------------------------------------------ approval stage


def test_it_category_review_runs_first_and_does_not_count_toward_four(db, users):
    wf.get_app_settings(db).threshold_amount = D("50")
    req = make_request(db, users["requestor"], amount="100", category="IT hardware")
    wf.submit(db, req, users["requestor"])
    labels = [s.label for s in sorted(req.current_steps, key=lambda s: s.sequence)]
    assert labels[0] == "IT / Security review" and len(req.approver_steps) == 4
    assert req.current_steps[0].is_review and req.current_steps[0].state == StepState.PENDING
    assert all(s.state == StepState.WAITING for s in req.approver_steps if s.sequence == 1)
    wf.decide(db, req, req.current_steps[0], users["itsec"], "approve", "No 889 concerns")
    assert next(s for s in req.current_steps if s.sequence == 1).state == StepState.PENDING


def test_reminder_then_escalation_once(db, users):
    req = make_request(db, users["requestor"])
    wf.submit(db, req, users["requestor"])
    step = req.current_steps[0]
    step.pending_since = datetime(2026, 11, 2, 9, tzinfo=UTC)  # a Monday
    r, e = wf.send_reminders(db, datetime(2026, 11, 3, 9, tzinfo=UTC))  # 1 business day
    assert (r, e) == (0, 0)
    r, e = wf.send_reminders(db, datetime(2026, 11, 4, 9, tzinfo=UTC))  # 2
    assert (r, e) == (1, 0)
    r, e = wf.send_reminders(db, datetime(2026, 11, 4, 15, tzinfo=UTC))  # same day: no repeat
    assert (r, e) == (0, 0)
    r, e = wf.send_reminders(db, datetime(2026, 11, 9, 9, tzinfo=UTC))  # 5 (weekend skipped)
    assert (r, e) == (1, 1)
    r, e = wf.send_reminders(db, datetime(2026, 11, 10, 9, tzinfo=UTC))
    assert e == 0, "escalate only once"


def test_business_days():
    assert wf.business_days_between(datetime(2026, 11, 6, tzinfo=UTC), datetime(2026, 11, 9, tzinfo=UTC)) == 1


def test_approval_limit_routes_to_admin(db, users):
    users["projlead"].approval_limit = D("50")
    req = make_request(db, users["requestor"], amount="100")
    wf.submit(db, req, users["requestor"])
    assert req.current_steps[0].state == StepState.UNASSIGNED
    assert "approval limit" in req.current_steps[0].comment


def test_group_member_over_limit_cannot_approve(db, users):
    users["finance"].approval_limit = D("10")
    req = make_request(db, users["requestor"], cost_type=CostType.INDIRECT)
    wf.submit(db, req, users["requestor"])
    # Frankie is the only Finance member and is over limit, so the step needs an admin.
    assert req.current_steps[1].state == StepState.UNASSIGNED and "approval limit" in req.current_steps[1].comment
    fin = db.scalar(select(ApprovalGroup).where(ApprovalGroup.name == "Finance"))
    fin.members.append(users["exec"])
    wf.decide(db, req, req.current_steps[0], users["hr"], "approve", "")
    wf.reassign_step(db, req, req.current_steps[1], users["buyer"], None, fin, "added a member")
    ok, why = wf.can_decide(req, req.current_steps[1], users["finance"])
    assert not ok and "limit" in why
    assert wf.can_decide(req, req.current_steps[1], users["exec"])[0]


def test_delegation_moves_pending_and_new_steps(db, users):
    req = make_request(db, users["requestor"])
    wf.submit(db, req, users["requestor"])
    moved = wf.set_delegation(db, users["projlead"], users["exec"], date.today() + timedelta(days=5), users["projlead"])
    assert moved == 1 and req.current_steps[0].user == users["exec"]
    other = make_request(db, users["requestor"])
    wf.submit(db, other, users["requestor"])
    assert other.current_steps[0].user == users["exec"] and "Delegated by" in other.current_steps[0].comment
    with pytest.raises(wf.WorkflowError, match="also delegating"):
        wf.set_delegation(db, users["hr"], users["projlead"], date.today() + timedelta(days=1), users["hr"])


def test_admin_separation_of_duties(db, users):
    own = make_request(db, users["buyer"])
    wf.submit(db, own, users["buyer"])
    with pytest.raises(wf.WorkflowError, match="own request"):
        wf.skip_step(db, own, own.current_steps[0], users["buyer"], "mine")
    req = make_request(db, users["requestor"])
    wf.submit(db, req, users["requestor"])
    with pytest.raises(wf.WorkflowError, match="yourself"):
        wf.reassign_step(db, req, req.current_steps[0], users["finance"], users["finance"], None, "x")
    fin = db.scalar(select(ApprovalGroup).where(ApprovalGroup.name == "Finance"))
    wf.reassign_step(db, req, req.current_steps[0], users["finance"], None, fin, "lead out")
    ok, why = wf.can_decide(req, req.current_steps[0], users["finance"])
    assert not ok and "re-routed" in why


# ------------------------------------------------------------------ purchase stage


def test_order_gate(db, users):
    req = make_request(db, users["requestor"], amount="20000")
    wf.submit(db, req, users["requestor"])
    approve_all(db, req, users)
    probs = " ".join(pu.order_problems(db, req))
    for text in (
        "PO number",
        "final order amount",
        "payment method",
        "vendor list",
        "price-reasonableness",
        "flowdown",
    ):
        assert text in probs
    ready_to_order(db, req, vendor(db, sam_excluded=True))
    assert "EXCLUDED" in " ".join(pu.order_problems(db, req))
    req.vendor_record.sam_excluded = False
    req.vendor_record.sam_checked_on = date.today() - timedelta(days=31)
    assert "SAM.gov" in " ".join(pu.order_problems(db, req))
    req.vendor_record.sam_checked_on = date.today()
    wf.set_status(db, req, users["buyer"], RequestStatus.ORDERED, "")
    assert req.business_size == "SB" and req.buyer == users["buyer"] and req.ordered_at


@pytest.mark.parametrize(("final", "reapproval"), [("114.99", False), ("115.00", False), ("115.01", True)])
def test_overrun_tolerance_15_percent(db, users, final, reapproval):
    req = make_request(db, users["requestor"], amount="100.00")
    wf.submit(db, req, users["requestor"])
    approve_all(db, req, users)
    req.final_order_amount = D(final)
    wf.after_admin_edit(db, req, users["buyer"], D("100"))
    assert (req.status == RequestStatus.IN_APPROVAL) is reapproval
    if reapproval:
        assert req.resume_status == RequestStatus.APPROVED and req.status_label.startswith("Re-approval")
        approve_all(db, req, users)
        assert req.status == RequestStatus.APPROVED and req.approved_basis_total == D(final)


def test_invoice_overrun_after_order_reapproves_and_returns_to_ordered(db, users):
    req = ordered_request(db, users)
    pu.add_invoice(db, req, users["buyer"], "INV-1", date.today(), D("130.00"))
    assert req.status == RequestStatus.IN_APPROVAL and req.resume_status == RequestStatus.ORDERED
    approve_all(db, req, users)
    assert req.status == RequestStatus.ORDERED


def test_rejected_overrun_blocks_closeout(db, users):
    req = ordered_request(db, users)
    pu.add_invoice(db, req, users["buyer"], "INV-1", date.today(), D("130.00"))
    step = next(s for s in req.current_steps if s.state == StepState.PENDING)
    wf.decide(db, req, step, users["projlead"], "reject", "Too much")
    assert req.status == RequestStatus.ORDERED
    assert any("never approved" in p for p in pu.closeout_problems(db, req))
    with pytest.raises(wf.WorkflowError, match="Don't pay"):
        pu.set_invoice_status(db, req, req.invoices[0], users["buyer"], InvoiceStatus.PAID, date.today(), "ACH")


# ------------------------------------------------------------------ receipt, payment, closeout


def test_requestor_confirms_receipt_partial_then_full(db, users):
    req = ordered_request(db, users)
    line = req.lines[0]
    line.quantity = D("4")
    with pytest.raises(wf.WorkflowError, match="requestor"):
        pu.record_receipt(db, req, users["buyer"], {line.id: D("1")}, date.today())
    pu.record_receipt(db, req, users["requestor"], {line.id: D("3")}, date.today())
    assert req.status == RequestStatus.ORDERED and "partly" in req.status_label
    with pytest.raises(wf.WorkflowError, match="more than"):
        pu.record_receipt(db, req, users["requestor"], {line.id: D("2")}, date.today())
    pu.record_receipt(db, req, users["buyer2"], {line.id: D("1")}, date.today(), on_behalf_reason="Requestor on leave")
    assert req.status == RequestStatus.RECEIVED and req.received_at
    pu.record_receipt(db, req, users["requestor"], {line.id: D("-1")}, date.today(), note="1 damaged, returned")
    assert req.status == RequestStatus.ORDERED


def test_closeout_checklist_and_close(db, users):
    req = ordered_request(db, users)
    pu.record_receipt(db, req, users["requestor"], {req.lines[0].id: req.lines[0].quantity}, date.today())
    probs = " ".join(pu.closeout_problems(db, req))
    assert "Record the invoice" in probs and "purchase order" in probs
    with pytest.raises(wf.WorkflowError, match="checklist"):
        wf.set_status(db, req, users["buyer"], RequestStatus.CLOSED, "")
    inv = pu.add_invoice(db, req, users["buyer"], "INV-9", date.today(), req.final_order_amount)
    pu.set_invoice_status(db, req, inv, users["finance"], InvoiceStatus.PAID, date.today(), "ACH 55")
    for cat in ("Purchase order", "Invoice"):
        db.add(
            Attachment(
                request_id=req.id,
                category=cat,
                filename=f"{cat}.pdf",
                content_type="application/pdf",
                size_bytes=1,
                sha256="0" * 64,
                storage_key=hashlib.sha256(cat.encode()).hexdigest()[:32],
                uploaded_by_id=users["buyer"].id,
            )
        )
    db.flush()
    db.refresh(req)
    assert pu.closeout_problems(db, req) == []
    wf.set_status(db, req, users["finance"], RequestStatus.CLOSED, "")
    assert req.status == RequestStatus.CLOSED and req.closed_at


def test_close_with_exceptions_needs_reason(db, users):
    req = ordered_request(db, users)
    pu.record_receipt(db, req, users["requestor"], {req.lines[0].id: req.lines[0].quantity}, date.today())
    with pytest.raises(wf.WorkflowError):
        wf.set_status(db, req, users["buyer"], RequestStatus.CLOSED, "", override=True)
    wf.set_status(db, req, users["buyer"], RequestStatus.CLOSED, "Vendor out of business; paid by card", override=True)
    assert req.status == RequestStatus.CLOSED
    assert any(e.action == "closed_with_exceptions" for e in req.events)


def test_assets_required_for_tagged_accounts(db, users):
    acct = db.scalar(select(Account).where(Account.name == "Direct Equipment"))
    assert acct.requires_asset_tag
    req = make_request(db, users["requestor"])
    req.account = acct
    req.lines[0].quantity = D("2")
    wf.submit(db, req, users["requestor"])
    approve_all(db, req, users)
    ready_to_order(db, req)
    wf.set_status(db, req, users["buyer"], RequestStatus.ORDERED, "")
    assert pu.assets_required(req) == 2
    assert any("Asset tags: 0 of 2" in p for p in pu.closeout_problems(db, req))
    pu.add_assets(db, req, users["requestor"], req.lines[0], "", [("T-1", "S1"), ("T-2", "S2")], "Lab 2", True)
    with pytest.raises(wf.WorkflowError, match="already recorded"):
        pu.add_assets(db, req, users["requestor"], None, "", [("t-1", "")], "", False)
    db.refresh(req)
    assert not any("Asset tags" in p for p in pu.closeout_problems(db, req))


# ------------------------------------------------------------------ reports and audit file


def test_reports_and_audit_zip(db, users):
    from app import auditfile, reports

    req = ordered_request(db, users)
    data = reports.build(db, None)
    assert data["count"] == 1 and data["small_pct"] == 100.0
    z = zipfile.ZipFile(io.BytesIO(auditfile.build_zip(req)))
    names = z.namelist()
    assert {"summary.html", "history.csv", "manifest.sha256"} <= set(names)
    manifest = z.read("manifest.sha256").decode()
    for name in ("summary.html", "history.csv"):
        assert f"{hashlib.sha256(z.read(name)).hexdigest()}  {name}" in manifest
    assert "PR " in z.read("summary.html").decode()


# ------------------------------------------------------------------ web


def test_web_receipt_queue_reports_vendors_me(client, db, users):
    req = ordered_request(db, users)
    db.commit()
    csrf = login(client, users["requestor"])
    page = client.get(f"/requests/{req.id}").text
    assert "Confirm receipt" in page
    r = client.post(
        f"/requests/{req.id}/receipts",
        data={"csrf_token": csrf, f"qty_{req.lines[0].id}": "1", "received_on": date.today().isoformat()},
    )
    assert r.status_code == 200
    db.expire_all()
    assert db.get(type(req), req.id).status == RequestStatus.RECEIVED
    assert client.get("/me").status_code == 200
    login(client, users["finance"])
    for path in (
        "/admin/queue",
        "/admin/reports",
        "/admin/vendors",
        "/admin/routing",
        "/admin/users",
        "/admin/reference",
    ):
        assert client.get(path).status_code == 200, path
    z = client.get(f"/admin/requests/{req.id}/audit.zip")
    assert z.headers["content-type"] == "application/zip"


def test_web_vendor_sam_check(client, db, users):
    csrf = login(client, users["buyer"])
    client.post(
        "/admin/vendors",
        data={
            "csrf_token": csrf,
            "name": "Acme",
            "uei": "abc123def456",
            "business_size": "WOSB",
            "sam_checked_today": "on",
        },
    )
    v = db.scalar(select(Vendor).where(Vendor.name == "Acme"))
    assert v.uei == "ABC123DEF456" and v.sam_checked_on == date.today()


def test_new_request_form_has_new_fields(client, users):
    login(client, users["requestor"])
    html = client.get("/requests/new").text
    for name in ("need_by_date", "category_id", "competition_type", "requested_for_id", "line_unit_of_measure"):
        assert f'name="{name}"' in html
    assert re.search(r"IT hardware \(needs IT / Security review\)", html)


def test_category_seed(db):
    it = db.scalar(select(PurchaseCategory).where(PurchaseCategory.name == "IT hardware"))
    assert it.review_group.name == "IT / Security"


def test_unrelated_edit_during_reapproval_does_not_restart_it(db, users):
    req = ordered_request(db, users)
    pu.add_invoice(db, req, users["buyer"], "INV-1", date.today(), D("130.00"))
    round_no = req.approval_round
    wf.after_admin_edit(db, req, users["buyer"], req.approval_amount)  # e.g. fixed a typo in the title
    assert req.approval_round == round_no
    pu.add_invoice(db, req, users["buyer"], "INV-2", date.today(), D("40.00"))  # now 170: >15% over 130
    assert req.approval_round == round_no + 1 and req.resume_status == RequestStatus.ORDERED
