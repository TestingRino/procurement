"""Admin request list, edit any field, re-routing, status, buyer and the buyer queue."""

from __future__ import annotations

from typing import Any

from fastapi import Depends, Form, HTTPException, Request
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app import purchasing
from app import workflow as wf
from app.auth import admin_user
from app.db import get_db
from app.models import (
    ApprovalStep,
    CostType,
    PaymentMethod,
    Project,
    PurchaseRequest,
    RequestStatus,
    StepState,
    User,
    Vendor,
    full_loading,
    list_loading,
)
from app.web.admin.shared import (
    admin_context,
    csrf,
    load_request,
    load_step,
    parse_assignee,
    purchasing_context,
    router,
    run_action,
)
from app.web.common import (
    PAGE_SIZE,
    apply_request_form,
    flash,
    make_pager,
    opt_int,
    parse_money,
    redirect,
    reference_choices,
    render,
)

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
    req = load_request(db, req_id)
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
    req = load_request(db, req_id, lock=True)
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
    req = load_request(db, req_id, lock=True)
    step = load_step(db, req, step_id)
    u, g = parse_assignee(db, assignee)
    return run_action(request, db, req, lambda: wf.reassign_step(db, req, step, user, u, g, reason), "Step reassigned.")


@router.post("/requests/{req_id}/steps/{step_id}/skip", dependencies=csrf)
def skip(
    req_id: int,
    step_id: int,
    request: Request,
    reason: str = Form(""),  # type: ignore[no-untyped-def]
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    req = load_request(db, req_id, lock=True)
    step = load_step(db, req, step_id)
    return run_action(request, db, req, lambda: wf.skip_step(db, req, step, user, reason), "Step skipped.")


@router.post("/requests/{req_id}/steps/{step_id}/remove", dependencies=csrf)
def remove(
    req_id: int,
    step_id: int,
    request: Request,
    reason: str = Form(""),  # type: ignore[no-untyped-def]
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    req = load_request(db, req_id, lock=True)
    step = load_step(db, req, step_id)
    return run_action(request, db, req, lambda: wf.remove_step(db, req, step, user, reason), "Step removed.")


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
    req = load_request(db, req_id, lock=True)
    u, g = parse_assignee(db, assignee)
    return run_action(request, db, req, lambda: wf.add_step(db, req, user, label, u, g, reason), "Step added.")


@router.post("/requests/{req_id}/restart", dependencies=csrf)
def restart(
    req_id: int,
    request: Request,
    reason: str = Form(""),  # type: ignore[no-untyped-def]
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    req = load_request(db, req_id, lock=True)
    return run_action(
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
    req = load_request(db, req_id, lock=True)
    try:
        new = RequestStatus(new_status)
    except ValueError:
        raise HTTPException(status_code=400) from None
    return run_action(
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
    req = load_request(db, req_id, lock=True)
    buyer = user if buyer_id == "me" else (db.get(User, opt_int(buyer_id) or 0) if opt_int(buyer_id) else None)
    run_action(request, db, req, lambda: purchasing.assign_buyer(db, req, user, buyer), "Buyer updated.")
    # Go back to the queue if that's where the button was pressed; never to another site.
    back = request.headers.get("referer", "")
    return redirect("/admin/queue" if back.split("?")[0].endswith("/admin/queue") else f"/requests/{req_id}")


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
        return (t - wf.local_date(r.approved_at)).days if r.approved_at else None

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
