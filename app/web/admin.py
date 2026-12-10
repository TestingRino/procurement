"""Admin (Procurement / Finance) pages: all requests, edit any field, re-route approvals,
procurement status, reference data, routing rules, users, and the PR Log export."""

from __future__ import annotations

import csv
import hashlib
import io
import secrets
from datetime import timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload
from starlette.datastructures import UploadFile as StarletteUploadFile

from app import history_import, importer, purchasing
from app import workflow as wf
from app.auth import admin_user
from app.config import get_settings
from app.db import get_db
from app.models import (
    MAX_APPROVERS,
    Account,
    ApprovalGroup,
    ApprovalStep,
    BusinessSize,
    CostType,
    Invoice,
    InvoiceStatus,
    Location,
    OutboxMessage,
    PaymentMethod,
    Project,
    PurchaseCategory,
    PurchaseRequest,
    RequestStatus,
    RouteKind,
    RouteRule,
    StepState,
    User,
    Vendor,
    full_loading,
    list_loading,
)
from app.security import verify_csrf
from app.web.common import (
    PAGE_SIZE,
    apply_request_form,
    flash,
    make_pager,
    opt_int,
    parse_date,
    parse_money,
    parse_qty,
    redirect,
    reference_choices,
    render,
)

router = APIRouter(prefix="/admin")
csrf = [Depends(verify_csrf)]


def admin_context(db: Session) -> dict[str, Any]:
    return {
        "all_users": db.scalars(select(User).where(User.is_active.is_(True)).order_by(User.display_name)).all(),
        "all_groups": db.scalars(
            select(ApprovalGroup).where(ApprovalGroup.is_active.is_(True)).order_by(ApprovalGroup.name)
        ).all(),
        "status_moves": wf.ADMIN_STATUS_MOVES,
        "open_states": wf.OPEN_STEP_STATES,
        "max_approvers": MAX_APPROVERS,
    }


def purchasing_context(db: Session) -> dict[str, Any]:
    return {
        "vendors": db.scalars(select(Vendor).where(Vendor.is_active.is_(True)).order_by(Vendor.name)).all(),
        "payment_methods": list(PaymentMethod),
        "invoice_statuses": list(InvoiceStatus),
        "buyers": [
            u
            for u in db.scalars(select(User).where(User.is_active.is_(True)).order_by(User.display_name)).all()
            if u.is_admin
        ],
    }


def _req(db: Session, req_id: int, lock: bool = False) -> PurchaseRequest:
    from app.web.requests import lock_request

    req = lock_request(db, req_id) if lock else db.get(PurchaseRequest, req_id)
    if req is None:
        raise HTTPException(status_code=404)
    return req


def _step(db: Session, req: PurchaseRequest, step_id: int) -> ApprovalStep:
    step = db.get(ApprovalStep, step_id)
    if step is None or step.request_id != req.id:
        raise HTTPException(status_code=404)
    return step


def _assignee(db: Session, raw: str) -> tuple[User | None, ApprovalGroup | None]:
    """Form value 'u:12' or 'g:3'."""
    kind, _, ident = raw.partition(":")
    n = opt_int(ident)
    if kind == "u" and n is not None:
        return db.get(User, n), None
    if kind == "g" and n is not None:
        return None, db.get(ApprovalGroup, n)
    return None, None


def _do(request: Request, db: Session, req: PurchaseRequest, fn, ok: str):  # type: ignore[no-untyped-def]
    try:
        fn()
        db.commit()
        flash(request, ok, "success")
    except wf.WorkflowError as e:
        db.rollback()
        flash(request, str(e), "error")
    return redirect(f"/requests/{req.id}#approvals")


# --------------------------------------------------------------------------- request list


@router.get("")
def dashboard(  # type: ignore[no-untyped-def]
    request: Request,
    status: str = "",
    cost_type: str = "",
    project_id: str = "",
    q: str = "",
    page: str = "",
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    query = select(PurchaseRequest).where(PurchaseRequest.status != RequestStatus.DRAFT)
    if status == "open":
        query = query.where(
            PurchaseRequest.status.in_([RequestStatus.IN_APPROVAL, RequestStatus.APPROVED, RequestStatus.ORDERED])
        )
    elif status in RequestStatus.__members__.values():
        query = query.where(PurchaseRequest.status == RequestStatus(status))
    if cost_type in ("direct", "indirect"):
        query = query.where(PurchaseRequest.cost_type == CostType(cost_type))
    if opt_int(project_id) is not None:
        query = query.where(PurchaseRequest.project_id == opt_int(project_id))
    if q:
        like = f"%{q}%"
        query = query.join(User, PurchaseRequest.requestor_id == User.id).where(
            or_(
                PurchaseRequest.pr_number.ilike(like),
                PurchaseRequest.title.ilike(like),
                PurchaseRequest.vendor.ilike(like),
                PurchaseRequest.po_number.ilike(like),
                User.display_name.ilike(like),
            )
        )
    total = db.scalar(select(func.count()).select_from(query.order_by(None).subquery())) or 0
    pager = make_pager(
        total, opt_int(page), {"status": status, "cost_type": cost_type, "project_id": project_id, "q": q}
    )
    rows = db.scalars(
        query.order_by(PurchaseRequest.id.desc()).options(*list_loading()).offset(pager["offset"]).limit(PAGE_SIZE)
    ).all()
    needs_routing = db.scalars(
        select(ApprovalStep)
        .join(PurchaseRequest)
        .where(
            PurchaseRequest.status == RequestStatus.IN_APPROVAL,
            ApprovalStep.round == PurchaseRequest.approval_round,
            ApprovalStep.state == StepState.UNASSIGNED,
        )
    ).all()
    counts = dict(db.execute(select(PurchaseRequest.status, func.count()).group_by(PurchaseRequest.status)).all())
    return render(
        request,
        "admin/dashboard.html",
        user=user,
        rows=rows,
        needs_routing=needs_routing,
        counts=counts,
        pager=pager,
        f={"status": status, "cost_type": cost_type, "project_id": project_id, "q": q},
        projects=db.scalars(select(Project).order_by(Project.name)).all(),
        config_problems=wf.validate_rules(db),
    )


# --------------------------------------------------------------------------- edit any field


@router.get("/requests/{req_id}/edit")
def edit_form(req_id: int, request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    req = _req(db, req_id)
    if req.is_party(user):
        flash(request, "This is your own request; another admin must edit it (separation of duties).", "error")
        return redirect(f"/requests/{req_id}")
    return render(
        request,
        "admin/request_edit.html",
        user=user,
        req=req,
        errors=[],
        **reference_choices(db),
        **admin_context(db),
        **purchasing_context(db),
    )


@router.post("/requests/{req_id}/edit", dependencies=csrf)
async def edit(req_id: int, request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    req = _req(db, req_id, lock=True)
    try:
        wf.require_admin(user, req)
    except wf.WorkflowError as e:
        raise HTTPException(status_code=403, detail=str(e)) from None
    form = await request.form()
    old_amount = req.approval_amount
    before = _snapshot(req)
    errors = apply_request_form(db, req, form)
    req.po_number = str(form.get("po_number", "")).strip()[:100]
    vid = opt_int(form.get("vendor_id"))
    req.vendor_record = db.get(Vendor, vid) if vid else None
    if req.vendor_record is not None:
        req.vendor = req.vendor_record.name
        req.business_size = req.vendor_record.business_size
    pm = str(form.get("payment_method", ""))
    req.payment_method = PaymentMethod(pm) if pm in PaymentMethod.__members__.values() else None
    req.price_reasonableness = str(form.get("price_reasonableness", "")).strip()
    req.prime_contract = str(form.get("prime_contract", "")).strip()[:200]
    req.dpas_rating = str(form.get("dpas_rating", "")).strip()[:20]
    req.flowdown_clauses = str(form.get("flowdown_clauses", "")).strip()
    req.flowdowns_confirmed = form.get("flowdowns_confirmed") == "on"
    req.order_method = str(form.get("order_method", "")).strip()[:100]
    req.confirmation_number = str(form.get("confirmation_number", "")).strip()[:100]
    if "received_dates" in form:  # legacy free-text field; receipts are recorded per line now
        req.received_dates = str(form.get("received_dates", "")).strip()[:200]
    req.final_order_amount = parse_money(form.get("final_order_amount"), "Final order amount", errors)
    buyer_id = opt_int(form.get("buyer_id"))
    req.buyer = db.get(User, buyer_id) if buyer_id else None
    if req.buyer is not None and req.is_party(req.buyer):
        errors.append("The buyer can't be the requestor.")
    pr_number = str(form.get("pr_number", "")).strip()[:20]
    if pr_number != (req.pr_number or ""):
        if pr_number and db.scalar(
            select(PurchaseRequest).where(PurchaseRequest.pr_number == pr_number, PurchaseRequest.id != req.id)
        ):
            errors.append(f"PR number {pr_number} is already used.")
        req.pr_number = pr_number or None
    reason = str(form.get("reason", "")).strip()
    if not reason:
        errors.append("Say why you are editing (kept in the history).")
    if req.status not in (RequestStatus.DRAFT, RequestStatus.RETURNED) and not req.imported_from:
        # Imported history predates the new required fields, so don't block edits on them.
        errors.extend(p for p in wf.validate_for_submit(db, req, check_dates=False) if "Remote delivery" not in p)
    if errors:
        resp = render(
            request,
            "admin/request_edit.html",
            422,
            user=user,
            req=req,
            errors=errors,
            **reference_choices(db),
            **admin_context(db),
            **purchasing_context(db),
        )
        db.rollback()
        return resp
    after = _snapshot(req)
    changes = {k: [before[k], after[k]] for k in after if before.get(k) != after[k]}
    wf.audit(
        db,
        req,
        user,
        "admin_edit",
        f"Edited by admin: {', '.join(changes) or 'no field changes'}",
        reason=reason,
        changes=changes,
    )
    try:
        wf.after_admin_edit(db, req, user, old_amount)
    except wf.WorkflowError as e:
        db.rollback()
        flash(request, str(e), "error")
        return redirect(f"/admin/requests/{req_id}/edit")
    db.commit()
    flash(request, "Saved.", "success")
    return redirect(f"/requests/{req_id}")


def _snapshot(req: PurchaseRequest) -> dict[str, Any]:
    return {
        "pr_number": req.pr_number,
        "title": req.title,
        "cost_type": req.cost_type.value,
        "project": req.project.label if req.project else None,
        "account": req.account.label if req.account else None,
        "location": req.location.name if req.location else None,
        "deliver_to_poc": req.deliver_to_poc,
        "technical_poc": req.technical_poc,
        "special_instructions": req.special_instructions,
        "shipping": str(req.shipping),
        "sales_tax": str(req.sales_tax),
        "total": str(req.total),
        "lines": [f"{li.description} x{li.quantity} @ {li.unit_price}" for li in req.lines],
        "po_number": req.po_number,
        "vendor": req.vendor,
        "business_size": req.business_size,
        "final_order_amount": str(req.final_order_amount) if req.final_order_amount is not None else None,
        "order_method": req.order_method,
        "confirmation_number": req.confirmation_number,
        "received_dates": req.received_dates,
        "buyer": req.buyer.display_name if req.buyer else None,
        "need_by_date": str(req.need_by_date),
        "category": req.category.name if req.category else None,
        "competition_type": req.competition_type.value if req.competition_type else None,
        "quotes_received": req.quotes_received,
        "sole_source_justification": req.sole_source_justification,
        "payment_method": req.payment_method.value if req.payment_method else None,
        "price_reasonableness": req.price_reasonableness,
        "prime_contract": req.prime_contract,
        "dpas_rating": req.dpas_rating,
        "flowdown_clauses": req.flowdown_clauses,
        "flowdowns_confirmed": req.flowdowns_confirmed,
        "lines_uom": [li.unit_of_measure for li in req.lines],
    }


# --------------------------------------------------------------------------- re-routing


@router.post("/requests/{req_id}/steps/{step_id}/reassign", dependencies=csrf)
def reassign(
    req_id: int,
    step_id: int,
    request: Request,
    assignee: str = Form(""),
    reason: str = Form(""),  # type: ignore[no-untyped-def]
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    req = _req(db, req_id, lock=True)
    step = _step(db, req, step_id)
    u, g = _assignee(db, assignee)
    return _do(request, db, req, lambda: wf.reassign_step(db, req, step, user, u, g, reason), "Step reassigned.")


@router.post("/requests/{req_id}/steps/{step_id}/skip", dependencies=csrf)
def skip(
    req_id: int,
    step_id: int,
    request: Request,
    reason: str = Form(""),  # type: ignore[no-untyped-def]
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    req = _req(db, req_id, lock=True)
    step = _step(db, req, step_id)
    return _do(request, db, req, lambda: wf.skip_step(db, req, step, user, reason), "Step skipped.")


@router.post("/requests/{req_id}/steps/{step_id}/remove", dependencies=csrf)
def remove(
    req_id: int,
    step_id: int,
    request: Request,
    reason: str = Form(""),  # type: ignore[no-untyped-def]
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    req = _req(db, req_id, lock=True)
    step = _step(db, req, step_id)
    return _do(request, db, req, lambda: wf.remove_step(db, req, step, user, reason), "Step removed.")


@router.post("/requests/{req_id}/steps/add", dependencies=csrf)
def add(
    req_id: int,
    request: Request,
    label: str = Form(""),
    assignee: str = Form(""),
    reason: str = Form(""),  # type: ignore[no-untyped-def]
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    req = _req(db, req_id, lock=True)
    u, g = _assignee(db, assignee)
    return _do(request, db, req, lambda: wf.add_step(db, req, user, label, u, g, reason), "Step added.")


@router.post("/requests/{req_id}/restart", dependencies=csrf)
def restart(
    req_id: int,
    request: Request,
    reason: str = Form(""),  # type: ignore[no-untyped-def]
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    req = _req(db, req_id, lock=True)
    return _do(
        request,
        db,
        req,
        lambda: wf.restart_approvals(db, req, user, reason),
        "Approvals restarted from the routing rules.",
    )


@router.post("/requests/{req_id}/status", dependencies=csrf)
def status(
    req_id: int,
    request: Request,
    new_status: str = Form(...),
    reason: str = Form(""),  # type: ignore[no-untyped-def]
    override: str = Form(""),
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    req = _req(db, req_id, lock=True)
    try:
        new = RequestStatus(new_status)
    except ValueError:
        raise HTTPException(status_code=400) from None
    return _do(
        request,
        db,
        req,
        lambda: wf.set_status(db, req, user, new, reason, override=override == "on"),
        f"Status set to {new.value}.",
    )


@router.post("/requests/{req_id}/buyer", dependencies=csrf)
def set_buyer(
    req_id: int,
    request: Request,
    buyer_id: str = Form(""),  # type: ignore[no-untyped-def]
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    req = _req(db, req_id, lock=True)
    buyer = user if buyer_id == "me" else (db.get(User, opt_int(buyer_id) or 0) if opt_int(buyer_id) else None)
    _do(request, db, req, lambda: purchasing.assign_buyer(db, req, user, buyer), "Buyer updated.")
    # Go back to the queue if that's where the button was pressed; never to another site.
    back = request.headers.get("referer", "")
    return redirect("/admin/queue" if back.split("?")[0].endswith("/admin/queue") else f"/requests/{req_id}")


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
    req = _req(db, req_id, lock=True)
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
    req = _req(db, req_id, lock=True)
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
    req = _req(db, req_id, lock=True)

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
    req = _req(db, req_id, lock=True)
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
    req = _req(db, req_id, lock=True)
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
    req = _req(db, req_id, lock=True)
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
    req = _req(db, req_id, lock=True)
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
    req = _req(db, req_id, lock=True)
    return _step_done(request, db, req, lambda: purchasing.assign_po_number(db, req, user), "PO number assigned.")


@router.post("/requests/{req_id}/po-review", dependencies=csrf)
def po_review(req_id: int, request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    req = _req(db, req_id, lock=True)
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
    req = _req(db, req_id, lock=True)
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
    req = _req(db, req_id, lock=True)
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
    req = _req(db, req_id, lock=True)
    errors: list[str] = []
    amt = parse_qty(amount, "Amount", errors)
    d = parse_date(invoice_date, "Invoice date", errors)
    if errors or amt is None or d is None:
        flash(request, " ".join(errors) or "Enter the invoice date and amount.", "error")
        return redirect(f"/requests/{req_id}#invoices")
    _do(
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
    req = _req(db, req_id, lock=True)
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
    _do(
        request,
        db,
        req,
        lambda: purchasing.set_invoice_status(db, req, inv, user, st, d, reference, note),
        f"Invoice {inv.invoice_number} marked {st.value}.",
    )
    return redirect(f"/requests/{req_id}#invoices")


# --------------------------------------------------------------------------- reference data


@router.get("/reference")
def reference(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    return render(
        request,
        "admin/reference.html",
        user=user,
        projects=db.scalars(select(Project).order_by(Project.is_active.desc(), Project.name)).all(),
        accounts=db.scalars(select(Account).order_by(Account.cost_type, Account.is_active.desc(), Account.name)).all(),
        locations=db.scalars(select(Location).order_by(Location.name)).all(),
        **admin_context(db),
    )


@router.post("/projects", dependencies=csrf)
async def save_project(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    f = await request.form()
    pid = opt_int(f.get("id"))
    p = db.get(Project, pid) if pid else Project()
    p.name = str(f.get("name", "")).strip()
    p.program_name = str(f.get("program_name", "")).strip()
    p.number = str(f.get("number", "")).strip()
    p.project_lead_id = opt_int(f.get("project_lead_id"))
    p.program_lead_id = opt_int(f.get("program_lead_id"))
    p.prime_contract = str(f.get("prime_contract", "")).strip()[:200]
    p.dpas_rating = str(f.get("dpas_rating", "")).strip()[:20]
    p.flowdown_clauses = str(f.get("flowdown_clauses", "")).strip()
    p.is_active = f.get("is_active") == "on" if pid else True
    if not p.name or not p.number:
        flash(request, "Project name and number are required.", "error")
        return redirect("/admin/reference#projects")
    if not pid:
        db.add(p)
    db.flush()
    wf.audit(
        db,
        None,
        user,
        "project_saved",
        f"Project {p.label} saved",
        project_lead_id=p.project_lead_id,
        program_lead_id=p.program_lead_id,
        active=p.is_active,
    )
    db.commit()
    flash(request, f"Saved project {p.label}. New requests route to its current leads.", "success")
    return redirect("/admin/reference#projects")


@router.post("/accounts", dependencies=csrf)
async def save_account(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    f = await request.form()
    aid = opt_int(f.get("id"))
    a = db.get(Account, aid) if aid else Account()
    try:
        a.cost_type = CostType(str(f.get("cost_type", "")))
    except ValueError:
        flash(request, "Choose Direct or Indirect.", "error")
        return redirect("/admin/reference#accounts")
    a.name = str(f.get("name", "")).strip()
    a.number = str(f.get("number", "")).strip()
    a.requires_asset_tag = f.get("requires_asset_tag") == "on"
    a.is_active = f.get("is_active") == "on" if aid else True
    if not a.name or not a.number:
        flash(request, "Account name and number are required.", "error")
        return redirect("/admin/reference#accounts")
    if not aid:
        db.add(a)
    db.flush()
    wf.audit(db, None, user, "account_saved", f"Account {a.label} saved", active=a.is_active)
    db.commit()
    flash(request, f"Saved account {a.label}.", "success")
    return redirect("/admin/reference#accounts")


@router.post("/locations", dependencies=csrf)
async def save_location(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    f = await request.form()
    lid = opt_int(f.get("id"))
    loc = db.get(Location, lid) if lid else Location()
    loc.name = str(f.get("name", "")).strip()
    loc.address = str(f.get("address", "")).strip()
    loc.is_remote = f.get("is_remote") == "on"
    loc.is_active = f.get("is_active") == "on" if lid else True
    if not loc.name:
        flash(request, "Location name is required.", "error")
        return redirect("/admin/reference#locations")
    if not lid:
        db.add(loc)
    db.flush()
    wf.audit(db, None, user, "location_saved", f"Location {loc.name} saved")
    db.commit()
    flash(request, f"Saved location {loc.name}.", "success")
    return redirect("/admin/reference#locations")


# --------------------------------------------------------------------------- routing rules + groups


@router.get("/routing")
def routing(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    rules = db.scalars(select(RouteRule).order_by(RouteRule.cost_type, RouteRule.sequence)).all()
    groups = db.scalars(select(ApprovalGroup).order_by(ApprovalGroup.name)).all()
    categories = db.scalars(
        select(PurchaseCategory).order_by(PurchaseCategory.is_active.desc(), PurchaseCategory.name)
    ).all()
    return render(
        request,
        "admin/routing.html",
        user=user,
        rules=rules,
        groups=groups,
        categories=categories,
        settings=wf.get_app_settings(db),
        kinds=list(RouteKind),
        problems=wf.validate_rules(db),
        po_warning=wf.po_review_warning(db),
        **admin_context(db),
    )


@router.post("/routing/rules", dependencies=csrf)
async def save_rules(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    """Replace the rule list for one cost type with the submitted rows (in order)."""
    f = await request.form()
    try:
        ct = CostType(str(f.get("cost_type", "")))
    except ValueError:
        raise HTTPException(status_code=400) from None
    kinds, labels, targets = f.getlist("kind"), f.getlist("label"), f.getlist("target")
    new_rules: list[RouteRule] = []
    for kind, label, target in zip(kinds, labels, targets, strict=False):
        if not kind:
            continue
        k = RouteKind(str(kind))
        r = RouteRule(
            cost_type=ct,
            sequence=len(new_rules) + 1,
            kind=k,
            label=str(label).strip() or k.value.replace("_", " ").title(),
        )
        if k in (RouteKind.GROUP, RouteKind.USER):
            u, g = _assignee(db, str(target))
            if (k == RouteKind.GROUP and g is None) or (k == RouteKind.USER and u is None):
                flash(request, f"Rule '{r.label}': choose a {'group' if k == RouteKind.GROUP else 'person'}.", "error")
                return redirect("/admin/routing")
            r.group, r.user = g, u
        if ct == CostType.INDIRECT and k in (RouteKind.PROJECT_LEAD, RouteKind.PROGRAM_LEAD):
            flash(
                request, "Indirect requests have no project, so they can't route to project or program leads.", "error"
            )
            return redirect("/admin/routing")
        new_rules.append(r)
    s = wf.get_app_settings(db)
    extra = 1 if (s.threshold_amount is not None and s.threshold_group_id) else 0
    if not new_rules or len(new_rules) + extra > MAX_APPROVERS:
        flash(
            request,
            f"Each cost type needs 1–{MAX_APPROVERS - extra} rules (the threshold step uses one of the {MAX_APPROVERS} slots).",
            "error",
        )
        return redirect("/admin/routing")
    for old in db.scalars(select(RouteRule).where(RouteRule.cost_type == ct)).all():
        db.delete(old)
    db.flush()
    db.add_all(new_rules)
    wf.audit(
        db,
        None,
        user,
        "routing_changed",
        f"{ct.value.title()} routing set",
        rules=[f"{r.sequence}. {r.label} ({r.kind.value})" for r in new_rules],
    )
    db.commit()
    flash(request, "Routing saved. It applies to requests submitted from now on.", "success")
    return redirect("/admin/routing")


@router.post("/routing/threshold", dependencies=csrf)
async def save_threshold(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    f = await request.form()
    errors: list[str] = []
    amount = parse_money(f.get("threshold_amount"), "Threshold", errors)
    gid = opt_int(f.get("threshold_group_id"))
    fy = opt_int(f.get("fiscal_year_start_month")) or 7
    tolerance = parse_money(f.get("overrun_tolerance_pct"), "Cost-increase tolerance", errors)
    price_threshold = parse_money(f.get("price_analysis_threshold"), "Price-analysis threshold", errors)
    sam_age = opt_int(f.get("sam_check_max_age_days"))
    if not errors and (tolerance is None or not sam_age):
        errors.append("Tolerance and SAM check age are required.")
    if not errors and not (tolerance <= 500 and 1 <= sam_age <= 3650):
        errors.append("The cost-increase tolerance can be at most 500%, and the SAM check age 1–3,650 days.")
    if errors or not 1 <= fy <= 12:
        flash(request, " ".join(errors) or "Fiscal year start month must be 1–12.", "error")
        return redirect("/admin/routing")
    s = wf.get_app_settings(db)
    old = (s.threshold_amount, s.threshold_group_id)
    s.threshold_amount, s.threshold_group_id = amount, gid
    s.threshold_label = str(f.get("threshold_label", "")).strip() or "Executive (over threshold)"
    s.fiscal_year_start_month = fy
    s.overrun_tolerance_pct = tolerance
    s.price_analysis_threshold = price_threshold
    s.sam_check_max_age_days = sam_age
    db.flush()
    problems = wf.validate_rules(db)
    if any("limit" in p for p in problems):
        db.rollback()
        flash(request, " ".join(problems), "error")
        return redirect("/admin/routing")
    wf.audit(
        db,
        None,
        user,
        "threshold_changed",
        f"Threshold set to {amount} → group {gid}",
        before=[str(old[0]), old[1]],
        fiscal_year_start_month=fy,
        overrun_tolerance_pct=tolerance,
        price_analysis_threshold=price_threshold,
        sam_check_max_age_days=sam_age,
    )
    db.commit()
    flash(request, "Settings saved.", "success")
    return redirect("/admin/routing")


@router.post("/routing/procedure", dependencies=csrf)
async def save_procedure(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    f = await request.form()
    errors: list[str] = []
    direct = parse_money(f.get("rfq_direct_threshold"), "RFQ threshold (Direct)", errors)
    indirect = parse_money(f.get("rfq_indirect_threshold"), "RFQ threshold (Indirect)", errors)
    po = parse_money(f.get("po_threshold"), "PO threshold", errors)
    box = str(f.get("procurement_mailbox", "")).strip()
    if box and ("@" not in box or " " in box or len(box) > 255):
        errors.append("The shared mailbox must be a single email address, like pr@yourdomain.")
    gid = opt_int(f.get("po_review_group_id"))
    if gid is not None and db.get(ApprovalGroup, gid) is None:
        errors.append("Choose an existing group for PO review.")
    if errors:
        flash(request, " ".join(errors), "error")
        return redirect("/admin/routing#procedure")
    s = wf.get_app_settings(db)
    keys = (
        "procurement_mailbox",
        "rfq_direct_threshold",
        "rfq_indirect_threshold",
        "po_threshold",
        "po_review_group_id",
    )
    before = {k: str(getattr(s, k)) for k in keys}
    s.procurement_mailbox, s.rfq_direct_threshold, s.rfq_indirect_threshold = box, direct, indirect
    s.po_threshold, s.po_review_group_id = po, gid
    wf.audit(
        db,
        None,
        user,
        "procedure_changed",
        "Procurement procedure settings changed",
        before=before,
        after={k: str(getattr(s, k)) for k in keys},
    )
    db.commit()
    flash(request, "Procedure settings saved.", "success")
    return redirect("/admin/routing#procedure")


@router.post("/routing/notifications", dependencies=csrf)
async def save_notifications(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    f = await request.form()
    vals = {
        k: opt_int(f.get(k))
        for k in ("reminder_after_days", "reminder_repeat_days", "reminder_max", "escalate_after_days")
    }
    limits = {
        "reminder_after_days": (0, 60),
        "reminder_repeat_days": (1, 30),
        "reminder_max": (0, 50),
        "escalate_after_days": (0, 60),
    }
    bad = [k for k, v in vals.items() if v is None or not limits[k][0] <= v <= limits[k][1]]
    if bad:
        flash(
            request,
            "Enter whole numbers: first reminder 0–60 days, repeat every 1–30 days, at most 0–50 "
            "reminders, escalate after 0–60 days.",
            "error",
        )
        return redirect("/admin/routing#notifications")
    s = wf.get_app_settings(db)
    before = {k: getattr(s, k) for k in (*vals, "notify_on_submit", "notify_on_step")}
    for k, v in vals.items():
        setattr(s, k, v)
    s.notify_on_submit = f.get("notify_on_submit") is not None
    s.notify_on_step = f.get("notify_on_step") is not None
    after = {k: getattr(s, k) for k in before}
    wf.audit(db, None, user, "notifications_changed", "Email notification settings changed", before=before, after=after)
    db.commit()
    flash(request, "Notification settings saved.", "success")
    return redirect("/admin/routing#notifications")


@router.get("/status")
def system_status(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    """The deep health checks with their details, plus the numbers an on-call person asks for first."""
    from app.health import overall_ok, run_checks

    checks = run_checks(db)
    counts = dict(db.execute(select(PurchaseRequest.status, func.count()).group_by(PurchaseRequest.status)).all())
    stuck = db.scalars(
        select(ApprovalStep)
        .join(PurchaseRequest)
        .where(
            PurchaseRequest.status == RequestStatus.IN_APPROVAL,
            ApprovalStep.round == PurchaseRequest.approval_round,
            ApprovalStep.state.in_([StepState.PENDING, StepState.UNASSIGNED]),
            ApprovalStep.escalated_at.is_not(None),
        )
    ).all()
    return render(
        request,
        "admin/status.html",
        user=user,
        checks=checks,
        ok=overall_ok(checks),
        counts=counts,
        escalated=stuck,
        env=get_settings().env,
        mail_backend=get_settings().mail_backend,
    )


@router.get("/email")
def email_log(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    """The most recent emails the app queued, so admins can confirm who was told what."""
    msgs = db.scalars(select(OutboxMessage).order_by(OutboxMessage.id.desc()).limit(200)).all()
    return render(request, "admin/email.html", user=user, msgs=msgs, mail_backend=get_settings().mail_backend)


@router.post("/groups", dependencies=csrf)
async def save_group(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    f = await request.form()
    gid = opt_int(f.get("id"))
    g = db.get(ApprovalGroup, gid) if gid else ApprovalGroup()
    g.name = str(f.get("name", "")).strip()
    if not g.name:
        flash(request, "Group name is required.", "error")
        return redirect("/admin/routing#groups")
    g.is_active = f.get("is_active") == "on" if gid else True
    member_ids = {n for n in (opt_int(x) for x in f.getlist("member_ids")) if n}
    g.members = list(db.scalars(select(User).where(User.id.in_(member_ids))).all()) if member_ids else []
    if not gid:
        db.add(g)
    db.flush()
    wf.audit(db, None, user, "group_saved", f"Group {g.name} saved", members=[m.email for m in g.members])
    db.commit()
    flash(request, f"Saved group {g.name}.", "success")
    return redirect("/admin/routing#groups")


# --------------------------------------------------------------------------- users


@router.get("/users")
def users(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    rows = db.scalars(
        select(User)
        .order_by(User.is_active.desc(), User.display_name)
        .options(selectinload(User.groups), selectinload(User.delegate))
    ).all()
    return render(request, "admin/users.html", user=user, rows=rows, local_auth=get_settings().local_auth)


@router.post("/users", dependencies=csrf)
async def save_user(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    """Pre-create people (so they can be project leads before first sign-in) or deactivate them."""
    f = await request.form()
    uid = opt_int(f.get("id"))
    if uid:
        u = db.get(User, uid)
        if u is None:
            raise HTTPException(status_code=404)
        errors: list[str] = []
        limit = parse_money(f.get("approval_limit"), "Approval limit", errors)
        if errors:
            flash(request, " ".join(errors), "error")
            return redirect("/admin/users")
        new_email = str(f.get("email", "")).strip().lower()
        if new_email and u.email.endswith("@" + history_import.PLACEHOLDER_DOMAIN):
            # Imported placeholder: set the real address so the person's first sign-in links to it.
            if "@" not in new_email or db.scalar(
                select(User).where(func.lower(User.email) == new_email, User.id != u.id)
            ):
                flash(request, f"{new_email} is not a valid, unused email address.", "error")
                return redirect("/admin/users")
            u.email = new_email
        u.is_active = f.get("is_active") == "on"
        u.display_name = str(f.get("display_name", u.display_name)).strip() or u.display_name
        old_limit, u.approval_limit = u.approval_limit, limit
        old_roles = u.roles
        if get_settings().local_auth and u.oid is None and u.id != user.id:
            # Local (non-SSO) accounts get their admin roles here; SSO users' roles come from Entra.
            # Nobody changes their own roles.
            picked = [r for r in ("procurement_admin", "finance_admin") if f.get(f"role_{r}") == "on"]
            u.roles = ",".join(picked)
        wf.audit(
            db,
            None,
            user,
            "user_saved",
            f"User {u.email} saved",
            active=u.is_active,
            approval_limit=[old_limit, limit],
            roles=[old_roles, u.roles],
        )
    else:
        email = str(f.get("email", "")).strip().lower()
        name = str(f.get("display_name", "")).strip()
        if "@" not in email or not name:
            flash(request, "Email and name are required.", "error")
            return redirect("/admin/users")
        if db.scalar(select(User).where(func.lower(User.email) == email)):
            flash(request, f"{email} already exists.", "error")
            return redirect("/admin/users")
        db.add(User(email=email, display_name=name))
        wf.audit(db, None, user, "user_created", f"User {email} pre-created")
    db.commit()
    if get_settings().local_auth:
        flash(request, "Saved. Roles set here apply to local accounts; Entra users get theirs from Entra.", "success")
    else:
        flash(request, "Saved. Admin roles are managed in Entra ID app roles, not here.", "success")
    return redirect("/admin/users")


@router.post("/users/{uid}/password", dependencies=csrf)
def set_user_password(
    uid: int,
    request: Request,
    password: str = Form(""),  # type: ignore[no-untyped-def]
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    """Give someone a temporary local password; they must change it at their next sign-in."""
    from app.auth import set_local_password

    if not get_settings().local_auth:
        raise HTTPException(status_code=404)
    target = db.get(User, uid)
    if target is None:
        raise HTTPException(status_code=404)
    if target.id == user.id:
        flash(request, "Change your own password under Out of office → Change password.", "error")
        return redirect("/admin/users")
    problems = set_local_password(db, target, password, actor=user, temporary=True)
    if problems:
        db.rollback()
        flash(request, " ".join(problems), "error")
        return redirect("/admin/users")
    db.commit()
    flash(
        request,
        f"Temporary password set for {target.display_name}. Give it to them directly; "
        "they'll choose their own at first sign-in.",
        "success",
    )
    return redirect("/admin/users")


# --------------------------------------------------------------------------- PR Log export


PR_LOG_COLUMNS = [
    "PR NO.",
    "PR DATE",
    "REQUESTOR (LAST NAME, FIRST NAME)",
    "PR TOTAL",
    "PO NO.",
    "FINAL ORDER AMOUNT",
    "DIFFERENCE (BETWEEN PR AND FINAL ORDER AMOUNT)",
    "VENDOR",
    "BUSINESS SIZE CLASSIFICATION",
    "DESCRIPTION",
    "PROGRAM NAME",
    "PROJECT NO.",
    "ACCOUNT NO.",
    "ORDER RECEIVED DATE(S)",
    "STATUS",
    "LATEST NOTE",
    "METHOD ORDERED BY",
    "CONFIRMATION NO.",
    "PROCESSED BY",
    "COST TYPE",
    "APPROVALS",
    "NEED BY",
    "CATEGORY",
    "COMPETITION",
    "VENDOR UEI",
    "PAYMENT METHOD",
    "INVOICED",
    "PAID",
    "ON BEHALF OF",
]


def _csv_safe(v: object) -> str:
    # Stop spreadsheet formula injection: Excel runs cells starting with = + - @.
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


@router.get("/export/procurement-logs.xlsx")
def export_logs(user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    """PR Log (one sheet per fiscal year, same headings as the old log), RFQ Log, PO Log, Receiving."""
    from app.logs import build_workbook

    data = build_workbook(db)
    name = f"Procurement-logs-{wf.now():%Y%m%dT%H%MZ}.xlsx"
    return StreamingResponse(
        iter([data]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.get("/export/pr-log.csv")
def export(user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    rows = db.scalars(
        select(PurchaseRequest)
        .where(PurchaseRequest.pr_number.is_not(None))
        .order_by(PurchaseRequest.id)
        .options(*full_loading())
    ).all()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(PR_LOG_COLUMNS)
    for r in rows:
        diff = r.order_difference
        approvals = "; ".join(
            f"{s.label}: {s.decided_by.display_name if s.decided_by else s.assignee_label} ({s.state.value})"
            for s in r.current_steps
        )
        w.writerow(
            [
                _csv_safe(x)
                for x in [
                    r.pr_number,
                    r.submitted_at.date().isoformat() if r.submitted_at else "",
                    r.requestor.display_name,
                    r.total,
                    r.po_number,
                    r.final_order_amount if r.final_order_amount is not None else "",
                    diff if diff is not None else "",
                    r.vendor,
                    r.business_size,
                    r.title,
                    r.project.program_name if r.project else "",
                    r.project.number if r.project else "",
                    r.account.number if r.account else "",
                    "; ".join(sorted({str(x.received_on) for x in r.receipts})) or r.received_dates,
                    r.status_label,
                    r.notes[-1].body if r.notes else "",
                    r.order_method,
                    r.confirmation_number,
                    r.buyer.display_name if r.buyer else "",
                    r.cost_type.value,
                    approvals,
                    r.need_by_date.isoformat() if r.need_by_date else "",
                    r.category.name if r.category else "",
                    r.competition_type.value if r.competition_type else "",
                    r.vendor_record.uei if r.vendor_record else "",
                    r.payment_method.value if r.payment_method else "",
                    r.invoiced_total if r.invoices else "",
                    "yes" if r.invoices and all(i.status == InvoiceStatus.PAID for i in r.invoices) else "",
                    r.submitted_by.display_name if r.submitted_by else "",
                ]
            ]
        )
    wf.audit(db, None, user, "exported", f"PR Log exported ({len(rows)} rows)")
    db.commit()
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="pr-log-{wf.now():%Y%m%d}.csv"'},
    )


# --------------------------------------------------------------------------- Deltek import


IMPORT_SESSION_KEY = "pending_import"


def _import_dir() -> Path:
    d = get_settings().upload_dir / "imports"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _import_options(f: Any) -> tuple[str, CostType | None, bool]:
    kind = str(f.get("kind", ""))
    ct_raw = str(f.get("default_cost_type", ""))
    ct = CostType(ct_raw) if ct_raw in ("direct", "indirect") else None
    return kind, ct, f.get("deactivate_missing") == "on"


@router.get("/import")
def import_form(request: Request, user: User = Depends(admin_user)):  # type: ignore[no-untyped-def]
    return render(request, "admin/import.html", user=user, plan=None)


@router.post("/import/preview", dependencies=csrf)
async def import_preview(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    f = await request.form()
    upload = f.get("file")
    kind, ct, deactivate = _import_options(f)
    close_completed = f.get("close_completed") == "on"
    if not isinstance(upload, StarletteUploadFile) or not upload.filename:
        flash(request, "Choose the file to import.", "error")
        return redirect("/admin/import")
    data = await upload.read(get_settings().upload_max_bytes + 1)
    if len(data) > get_settings().upload_max_bytes:
        flash(request, "The file is too large. Filter the Deltek export (e.g. active projects only).", "error")
        return redirect("/admin/import")
    try:
        rows = (
            history_import.read_pr_log(upload.filename, data)
            if kind == "pr_log"
            else importer.read_table(upload.filename, data)
        )
        if kind == "pr_log":
            plan = history_import.plan_pr_log(db, rows, close_completed=close_completed)
        else:
            plan = importer.plan_import(db, kind, rows, default_cost_type=ct, deactivate_missing=deactivate)
    except importer.ImportFileError as e:
        flash(request, str(e), "error")
        return redirect("/admin/import")
    finally:
        db.rollback()  # planning never writes, but make sure
    # Keep the exact file so "Apply" imports what was previewed; it stays as the import record.
    token = secrets.token_hex(16)
    suffix = Path(upload.filename).suffix.lower()
    (_import_dir() / f"{token}{suffix}").write_bytes(data)
    request.session[IMPORT_SESSION_KEY] = {
        "token": token,
        "suffix": suffix,
        "filename": upload.filename[:200],
        "kind": kind,
        "cost_type": ct.value if ct else "",
        "deactivate": deactivate,
        "close_completed": close_completed,
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    return render(request, "admin/import.html", user=user, plan=plan, pending=request.session[IMPORT_SESSION_KEY])


@router.post("/import/apply", dependencies=csrf)
def import_apply(
    request: Request, token: str = Form(""), user: User = Depends(admin_user), db: Session = Depends(get_db)
):  # type: ignore[no-untyped-def]
    pending = request.session.get(IMPORT_SESSION_KEY)
    if not pending or pending.get("token") != token or not token.isalnum():
        flash(request, "That preview has expired. Upload the file again.", "error")
        return redirect("/admin/import")
    path = _import_dir() / f"{token}{pending['suffix']}"
    data = path.read_bytes()
    ct = CostType(pending["cost_type"]) if pending["cost_type"] else None
    try:
        rows = (
            history_import.read_pr_log(pending["filename"], data)
            if pending["kind"] == "pr_log"
            else importer.read_table(pending["filename"], data)
        )
        if pending["kind"] == "pr_log":
            plan = history_import.apply_pr_log(
                db, rows, user, pending["filename"], close_completed=pending.get("close_completed", True)
            )
        else:
            plan = importer.apply_import(
                db, pending["kind"], rows, default_cost_type=ct, deactivate_missing=pending["deactivate"]
            )
    except importer.ImportFileError as e:
        db.rollback()
        flash(request, str(e), "error")
        return redirect("/admin/import")
    summary = {a: plan.count(a) for a in ("add", "update", "deactivate", "unchanged", "skip")}
    wf.audit(
        db,
        None,
        user,
        "reference_imported",
        f"Imported {pending['kind']} from {pending['filename']}: " + ", ".join(f"{v} {k}" for k, v in summary.items()),
        file=pending["filename"],
        sha256=pending["sha256"],
        stored_as=path.name,
        columns=plan.columns,
        changes=[
            f"{c.action} {c.number}: {'; '.join(c.details)}"
            for c in plan.changes
            if c.action in ("add", "update", "deactivate")
        ][:500],
    )
    db.commit()
    request.session.pop(IMPORT_SESSION_KEY, None)
    flash(
        request,
        f"Import done: {summary['add']} added, {summary['update']} updated, {summary['deactivate']} deactivated, "
        f"{summary['skip']} skipped.",
        "success",
    )
    return redirect("/admin?status=" if pending["kind"] == "pr_log" else f"/admin/reference#{pending['kind']}")


# --------------------------------------------------------------------------- vendors


@router.get("/vendors")
def vendors(
    request: Request,
    q: str = "",
    page: str = "",
    user: User = Depends(admin_user),  # type: ignore[no-untyped-def]
    db: Session = Depends(get_db),
):
    query = select(Vendor)
    if q.strip():
        like = f"%{q.strip()}%"
        query = query.where(or_(Vendor.name.ilike(like), Vendor.uei.ilike(like), Vendor.cage.ilike(like)))
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    pager = make_pager(total, opt_int(page), {"q": q.strip()}, size=100)
    rows = db.scalars(query.order_by(Vendor.is_active.desc(), Vendor.name).offset(pager["offset"]).limit(100)).all()
    max_age = wf.get_app_settings(db).sam_check_max_age_days
    return render(
        request,
        "admin/vendors.html",
        user=user,
        rows=rows,
        pager=pager,
        q=q.strip(),
        sizes=list(BusinessSize),
        today=wf.today(),
        stale_before=wf.today() - timedelta(days=max_age),
        max_age=max_age,
    )


@router.post("/vendors", dependencies=csrf)
async def save_vendor(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    f = await request.form()
    vid = opt_int(f.get("id"))
    v = db.get(Vendor, vid) if vid else Vendor()
    name = str(f.get("name", "")).strip()[:200]
    if not name:
        flash(request, "Vendor name is required.", "error")
        return redirect("/admin/vendors")
    dup = db.scalar(select(Vendor).where(func.lower(Vendor.name) == name.lower(), Vendor.id != (vid or 0)))
    if dup is not None:
        flash(request, f"A vendor named {dup.name} already exists.", "error")
        return redirect("/admin/vendors")
    before = (v.sam_checked_on, v.sam_excluded)
    errors: list[str] = []
    expires = parse_date(f.get("sam_expires_on"), "SAM registration expires", errors)
    codes = [c for c in f.getlist("business_size") if c in BusinessSize.__members__]
    if "LB" in codes and len(codes) > 1:
        errors.append("A large business (LB) can't also be small or socio-economic; pick LB alone.")
    if errors:
        flash(request, " ".join(errors), "error")
        return redirect("/admin/vendors")
    v.name = name
    v.uei = str(f.get("uei", "")).strip().upper()[:12]
    v.cage = str(f.get("cage", "")).strip().upper()[:5]
    v.business_size = "; ".join(c for c in BusinessSize.__members__ if c in codes)  # e.g. "SB; WOSB"
    v.sam_expires_on = expires
    v.notes = str(f.get("notes", "")).strip()
    v.sam_excluded = f.get("sam_excluded") == "on"
    v.is_active = f.get("is_active") == "on" if vid else True
    if f.get("sam_checked_today") == "on":
        v.sam_checked_on = wf.today()
    if not vid:
        db.add(v)
    db.flush()
    wf.audit(
        db,
        None,
        user,
        "vendor_saved",
        f"Vendor {v.name} saved",
        uei=v.uei,
        business_size=v.business_size,
        sam_checked_on=[before[0], v.sam_checked_on],
        sam_excluded=[before[1], v.sam_excluded],
        sam_expires_on=v.sam_expires_on,
    )
    db.commit()
    flash(request, f"Saved vendor {v.name}.", "success")
    return redirect("/admin/vendors")


# --------------------------------------------------------------------------- categories


@router.post("/categories", dependencies=csrf)
async def save_category(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    f = await request.form()
    cid = opt_int(f.get("id"))
    c = db.get(PurchaseCategory, cid) if cid else PurchaseCategory()
    c.name = str(f.get("name", "")).strip()[:100]
    if not c.name:
        flash(request, "Category name is required.", "error")
        return redirect("/admin/routing#categories")
    gid = opt_int(f.get("review_group_id"))
    c.review_group_id = gid
    c.review_label = str(f.get("review_label", "")).strip()[:100] or ("Review" if gid else "")
    c.is_active = f.get("is_active") == "on" if cid else True
    if not cid:
        db.add(c)
    db.flush()
    wf.audit(db, None, user, "category_saved", f"Category {c.name} saved", review_group_id=gid, active=c.is_active)
    db.commit()
    flash(request, f"Saved category {c.name}.", "success")
    return redirect("/admin/routing#categories")


# --------------------------------------------------------------------------- delegation (admin on behalf)


@router.post("/users/{uid}/delegation", dependencies=csrf)
def user_delegation(
    uid: int,
    request: Request,
    delegate_id: str = Form(""),
    until: str = Form(""),  # type: ignore[no-untyped-def]
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    target = db.get(User, uid)
    if target is None:
        raise HTTPException(status_code=404)
    errors: list[str] = []
    d = db.get(User, opt_int(delegate_id)) if opt_int(delegate_id) else None
    until_d = parse_date(until, "Until", errors)
    if errors:
        flash(request, " ".join(errors), "error")
        return redirect("/admin/users")
    try:
        moved = wf.set_delegation(db, target, d, until_d, user)
        db.commit()
        flash(request, f"Delegation saved for {target.display_name}; {moved} waiting approval(s) moved.", "success")
    except wf.WorkflowError as e:
        db.rollback()
        flash(request, str(e), "error")
    return redirect("/admin/users")


# --------------------------------------------------------------------------- buyer queue


@router.get("/queue")
def queue(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    open_statuses = [RequestStatus.APPROVED, RequestStatus.ORDERED, RequestStatus.RECEIVED]
    rows = db.scalars(
        select(PurchaseRequest)
        .where(or_(PurchaseRequest.status.in_(open_statuses), PurchaseRequest.resume_status.in_(open_statuses)))
        .order_by(PurchaseRequest.need_by_date.is_(None), PurchaseRequest.need_by_date, PurchaseRequest.id)
        .options(*full_loading())
    ).all()
    t = wf.today()

    def age(r: PurchaseRequest) -> int | None:
        return (t - r.approved_at.date()).days if r.approved_at else None

    # The PR Tracker (HR procedure step 7): new approvals wait for a Rep to accept them.
    # Rows brought in from the old PR Log are history: they never "wait for a Rep", and sit in their own
    # collapsed group so hundreds of old orders don't bury the live ones.
    live = [r for r in rows if not r.imported_from]
    groups = {
        "unassigned": [r for r in live if r.buyer_id is None or not r.pr_number],
        "mine": [r for r in live if r.buyer_id == user.id and r.pr_number],
        "others": [r for r in live if r.buyer_id not in (None, user.id) and r.pr_number],
        "imported": [r for r in rows if r.imported_from],
    }
    return render(
        request,
        "admin/queue.html",
        user=user,
        groups=groups,
        age=age,
        today=t,
        checklist=lambda r: purchasing.checklist(db, r),
        stage=lambda r: purchasing.stage(db, r),
    )


# --------------------------------------------------------------------------- reports


@router.get("/reports")
def reports(request: Request, fy: str = "", user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    from app import reports as rpt

    years = rpt.fiscal_years(db)
    year = opt_int(fy) if opt_int(fy) and 1900 <= opt_int(fy) <= 2200 else (years[0] if years else None)
    return render(request, "admin/reports.html", user=user, years=years, year=year, r=rpt.build(db, year))


# --------------------------------------------------------------------------- audit file


@router.get("/requests/{req_id}/audit.zip")
def audit_zip(req_id: int, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    from app import auditfile

    req = _req(db, req_id)
    data = auditfile.build_zip(req)
    wf.audit(db, req, user, "audit_file_exported", "Audit file (ZIP) downloaded", size=len(data))
    db.commit()
    name = f"{req.ref.replace(' ', '-').replace('#', '')}-audit-{wf.now():%Y%m%dT%H%MZ}.zip"
    return StreamingResponse(
        iter([data]), media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{name}"'}
    )
