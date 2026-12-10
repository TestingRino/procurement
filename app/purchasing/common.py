"""Statuses and helpers shared by the purchasing modules."""

from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    AuditEvent,
    PurchaseRequest,
    RequestStatus,
    User,
)

PR_NUMBER_RE = re.compile(r"^\d{3,4}-\d{2}$")

# Statuses where purchasing work happens. During a re-approval of a cost increase the request is
# IN_APPROVAL with resume_status set; receiving and invoicing can carry on meanwhile.
PURCHASING = {RequestStatus.APPROVED, RequestStatus.ORDERED, RequestStatus.RECEIVED}
AFTER_ORDER = {RequestStatus.ORDERED, RequestStatus.RECEIVED}


def effective_status(req: PurchaseRequest) -> RequestStatus:
    return req.resume_status if req.resume_status is not None else req.status


def placed_order(db: Session, req: PurchaseRequest, user: User) -> bool:
    """Whether `user` is the admin who moved this request to Ordered, read from its audit history."""
    q = select(AuditEvent.id).where(
        AuditEvent.request_id == req.id,
        AuditEvent.actor_id == user.id,
        AuditEvent.action == "status_changed",
        AuditEvent.summary.like(f"%\u2192 {RequestStatus.ORDERED.value}"),
    )
    return db.scalar(q.limit(1)) is not None


def require_not_orderer(db: Session, req: PurchaseRequest, user: User, what: str) -> None:
    """Separation of duties (REQ-004): whoever placed the order cannot also `what` for the same request."""
    from app.workflow import WorkflowError

    if placed_order(db, req, user):
        raise WorkflowError(f"You placed this order, so another admin must {what} (separation of duties).")
