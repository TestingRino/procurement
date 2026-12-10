"""Admin procedure steps 6-15 (accept, vendor, RFQ, quotes, PO) and invoices."""

from __future__ import annotations

from fastapi import Depends, Form, HTTPException, Request
from sqlalchemy.orm import Session

from app import purchasing
from app import workflow as wf
from app.auth import admin_user
from app.db import get_db
from app.models import (
    Invoice,
    InvoiceStatus,
    PurchaseRequest,
    User,
    Vendor,
)
from app.web.admin.shared import (
    csrf,
    load_request,
    router,
    run_action,
)
from app.web.common import (
    flash,
    opt_int,
    parse_date,
    parse_money,
    parse_qty,
    redirect,
)

# --------------------------------------------------------------------------- HR procedure steps 6-15


def _step_done(request: Request, db: Session, req: PurchaseRequest, fn, ok: str):  # type: ignore[no-untyped-def]
    try:
        fn()
        db.commit()
        flash(request, ok, "success")
    except wf.WorkflowError as e:
        db.rollback()
        flash(request, str(e), "error")
    return redirect(f"/requests/{req.id}#procurement")


@router.post("/requests/{req_id}/accept", dependencies=csrf)
def accept(
    req_id: int,
    request: Request,
    pr_number: str = Form(""),
    user: User = Depends(admin_user),  # type: ignore[no-untyped-def]
    db: Session = Depends(get_db),
):
    req = load_request(db, req_id, lock=True)
    return _step_done(
        request,
        db,
        req,
        lambda: purchasing.accept(db, req, user, pr_number),
        "Accepted. The PR number is assigned and the requestor has been told.",
    )


@router.post("/requests/{req_id}/procurement-return", dependencies=csrf)
def procurement_return(
    req_id: int,
    request: Request,
    comment: str = Form(""),
    user: User = Depends(admin_user),  # type: ignore[no-untyped-def]
    db: Session = Depends(get_db),
):
    req = load_request(db, req_id, lock=True)
    return _step_done(
        request, db, req, lambda: purchasing.return_to_requestor(db, req, user, comment), "Returned to the requestor."
    )


@router.post("/requests/{req_id}/vendor", dependencies=csrf)
def set_vendor(
    req_id: int,
    request: Request,
    vendor_id: str = Form(""),
    user: User = Depends(admin_user),  # type: ignore[no-untyped-def]
    db: Session = Depends(get_db),
):
    req = load_request(db, req_id, lock=True)

    def go() -> None:
        purchasing._require_working(user, req)
        v = db.get(Vendor, opt_int(vendor_id)) if opt_int(vendor_id) else None
        if v is None:
            raise wf.WorkflowError("Choose a vendor (add new ones under Vendors first).")
        req.vendor_record = v
        wf.audit(db, req, user, "vendor_set", f"Vendor set to {v.name}")

    return _step_done(request, db, req, go, "Vendor set.")


@router.post("/requests/{req_id}/rfq-number", dependencies=csrf)
def rfq_number(req_id: int, request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    req = load_request(db, req_id, lock=True)
    return _step_done(request, db, req, lambda: purchasing.assign_rfq_number(db, req, user), "RFQ number assigned.")


@router.post("/requests/{req_id}/rfq", dependencies=csrf)
def rfq_dates(
    req_id: int,
    request: Request,
    issued: str = Form(""),
    due: str = Form(""),  # type: ignore[no-untyped-def]
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    req = load_request(db, req_id, lock=True)
    errors: list[str] = []
    i, d = parse_date(issued, "RFQ sent", errors), parse_date(due, "Quotes due", errors)
    if errors:
        flash(request, " ".join(errors), "error")
        return redirect(f"/requests/{req.id}#procurement")
    return _step_done(request, db, req, lambda: purchasing.update_rfq(db, req, user, i, d), "RFQ dates saved.")


@router.post("/requests/{req_id}/quotes", dependencies=csrf)
def add_quote(
    req_id: int,
    request: Request,
    vendor_name: str = Form(""),
    amount: str = Form(""),  # type: ignore[no-untyped-def]
    received_on: str = Form(""),
    notes: str = Form(""),
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    req = load_request(db, req_id, lock=True)
    errors: list[str] = []
    amt = parse_money(amount, "Quote amount", errors)
    on = parse_date(received_on, "Received", errors)
    if errors or amt is None:
        flash(request, " ".join(errors) or "Enter the quote amount.", "error")
        return redirect(f"/requests/{req.id}#procurement")
    return _step_done(
        request,
        db,
        req,
        lambda: purchasing.add_quote(db, req, user, vendor_name, amt, on, notes),
        "Quote added to the summary.",
    )


@router.post("/requests/{req_id}/quotes/select", dependencies=csrf)
def select_quote(
    req_id: int,
    request: Request,
    quote_id: str = Form(""),
    confirmed_by: str = Form(""),  # type: ignore[no-untyped-def]
    confirmed_on: str = Form(""),
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    req = load_request(db, req_id, lock=True)
    errors: list[str] = []
    on = parse_date(confirmed_on, "Confirmed on", errors)
    if errors:
        flash(request, " ".join(errors), "error")
        return redirect(f"/requests/{req.id}#procurement")
    return _step_done(
        request,
        db,
        req,
        lambda: purchasing.select_quote(db, req, user, opt_int(quote_id) or 0, confirmed_by, on),
        "Selected bidder recorded.",
    )


@router.post("/requests/{req_id}/po-number", dependencies=csrf)
def po_number(req_id: int, request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    req = load_request(db, req_id, lock=True)
    return _step_done(request, db, req, lambda: purchasing.assign_po_number(db, req, user), "PO number assigned.")


@router.post("/requests/{req_id}/po-review", dependencies=csrf)
def po_review(req_id: int, request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    req = load_request(db, req_id, lock=True)
    return _step_done(
        request,
        db,
        req,
        lambda: purchasing.submit_po_for_review(db, req, user),
        "Draft PO sent to Procurement Management for review.",
    )


@router.post("/requests/{req_id}/po-decision", dependencies=csrf)
def po_decision(
    req_id: int,
    request: Request,
    decision: str = Form(""),
    comment: str = Form(""),  # type: ignore[no-untyped-def]
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    req = load_request(db, req_id, lock=True)
    return _step_done(
        request, db, req, lambda: purchasing.review_po(db, req, user, decision, comment), "PO review recorded."
    )


@router.post("/requests/{req_id}/po-executed", dependencies=csrf)
def po_executed(
    req_id: int,
    request: Request,
    executed_on: str = Form(""),
    user: User = Depends(admin_user),  # type: ignore[no-untyped-def]
    db: Session = Depends(get_db),
):
    req = load_request(db, req_id, lock=True)
    errors: list[str] = []
    on = parse_date(executed_on, "Executed on", errors) or wf.today()
    if errors:
        flash(request, " ".join(errors), "error")
        return redirect(f"/requests/{req.id}#procurement")
    return _step_done(
        request, db, req, lambda: purchasing.record_po_executed(db, req, user, on), "PO execution date recorded."
    )


@router.post("/requests/{req_id}/invoices", dependencies=csrf)
def add_invoice(
    req_id: int,
    request: Request,
    invoice_number: str = Form(""),
    invoice_date: str = Form(""),  # type: ignore[no-untyped-def]
    amount: str = Form(""),
    note: str = Form(""),
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    req = load_request(db, req_id, lock=True)
    errors: list[str] = []
    amt = parse_qty(amount, "Amount", errors)
    d = parse_date(invoice_date, "Invoice date", errors)
    if errors or amt is None or d is None:
        flash(request, " ".join(errors) or "Enter the invoice date and amount.", "error")
        return redirect(f"/requests/{req_id}#invoices")
    run_action(
        request,
        db,
        req,
        lambda: purchasing.add_invoice(db, req, user, invoice_number, d, amt, note),
        "Invoice recorded.",
    )
    return redirect(f"/requests/{req_id}#invoices")


@router.post("/requests/{req_id}/invoices/{inv_id}/status", dependencies=csrf)
def invoice_status(
    req_id: int,
    inv_id: int,
    request: Request,
    status: str = Form(...),
    paid_on: str = Form(""),  # type: ignore[no-untyped-def]
    reference: str = Form(""),
    note: str = Form(""),
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    req = load_request(db, req_id, lock=True)
    inv = db.get(Invoice, inv_id)
    if inv is None or inv.request_id != req.id:
        raise HTTPException(status_code=404)
    try:
        st = InvoiceStatus(status)
    except ValueError:
        raise HTTPException(status_code=400) from None
    errors: list[str] = []
    d = parse_date(paid_on, "Paid on", errors)
    if errors:
        flash(request, " ".join(errors), "error")
        return redirect(f"/requests/{req_id}#invoices")
    run_action(
        request,
        db,
        req,
        lambda: purchasing.set_invoice_status(db, req, inv, user, st, d, reference, note),
        f"Invoice {inv.invoice_number} marked {st.value}.",
    )
    return redirect(f"/requests/{req_id}#invoices")
