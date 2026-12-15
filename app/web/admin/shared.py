"""Helpers shared by the admin pages."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import workflow as wf
from app.models import (
    MAX_APPROVERS,
    ApprovalGroup,
    ApprovalStep,
    InvoiceStatus,
    PaymentMethod,
    PurchaseRequest,
    User,
    Vendor,
)
from app.security import verify_csrf
from app.web.common import (
    flash,
    opt_int,
    redirect,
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


def load_request(db: Session, req_id: int, lock: bool = False) -> PurchaseRequest:
    from app.web.requests import lock_request

    req = lock_request(db, req_id) if lock else db.get(PurchaseRequest, req_id)
    if req is None:
        raise HTTPException(status_code=404)
    return req


def load_step(db: Session, req: PurchaseRequest, step_id: int) -> ApprovalStep:
    step = db.get(ApprovalStep, step_id)
    if step is None or step.request_id != req.id:
        raise HTTPException(status_code=404)
    return step


def parse_assignee(db: Session, raw: str) -> tuple[User | None, ApprovalGroup | None]:
    """Form value 'u:12' or 'g:3'."""
    kind, _, ident = raw.partition(":")
    n = opt_int(ident)
    if kind == "u" and n is not None:
        return db.get(User, n), None
    if kind == "g" and n is not None:
        return None, db.get(ApprovalGroup, n)
    return None, None


def run_action(request: Request, db: Session, req: PurchaseRequest, fn, ok: str):  # type: ignore[no-untyped-def]
    try:
        fn()
        db.commit()
        flash(request, ok, "success")
    except wf.WorkflowError as e:
        db.rollback()
        flash(request, str(e), "error")
    return redirect(f"/requests/{req.id}#approvals")
