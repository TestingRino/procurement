"""What the tracker and the request page show: checklists, stage and the Procurement panel."""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import (
    NEW_VENDOR_CATEGORIES,
    PO_CATEGORY,
    VETTING_CATEGORIES,
    CostType,
    PurchaseRequest,
    RequestStatus,
    User,
)
from app.purchasing.common import AFTER_ORDER, effective_status
from app.purchasing.fulfilment import closeout_problems
from app.purchasing.ordering import order_advice, order_problems, sam_problems
from app.purchasing.procedure import can_review_po, po_required, rfq_required
from app.workflow import (
    get_app_settings,
)


def checklist(db: Session, req: PurchaseRequest) -> dict[str, list[str] | bool]:
    """For the detail page: what's still needed to order, and to close."""
    status = effective_status(req)
    return {
        "order": order_problems(db, req) if status == RequestStatus.APPROVED else [],
        "close": closeout_problems(db, req) if status in AFTER_ORDER else [],
        "advice": order_advice(db, req) if status == RequestStatus.APPROVED else [],
        "sam": sam_problems(req) if status == RequestStatus.APPROVED else [],
        "sam_pilot": get_settings().pilot_order_override,
    }


def stage(db: Session, req: PurchaseRequest) -> str:
    """Where a request is in Procurement's process, for the tracker (HR step 7)."""
    st = effective_status(req)
    if st == RequestStatus.CLOSED:
        return "Closed"
    if st == RequestStatus.RECEIVED:
        return "Received"
    if st == RequestStatus.ORDERED:
        return "Ordered" + ("" if req.po_executed_on or not req.po_number else ", PO not yet executed")
    if st != RequestStatus.APPROVED:
        return req.status_label
    if not req.pr_number:
        return "Waiting for Rep"
    if req.po_review_state == "pending":
        return "PO in review"
    if req.po_review_state == "returned":
        return "PO returned"
    if req.rfq_number and not any(q.selected for q in req.quotes):
        return "Quotes in" if req.quotes else "RFQ out"
    if not order_problems(db, req):
        return "Ready to order"
    if rfq_required(db, req) and not req.rfq_number:
        return "RFQ needed"
    return "Vetting vendor / preparing order"


def procurement_view(db: Session, req: PurchaseRequest, user: User) -> dict:
    """What the request page's Procurement panel shows: each HR step and whether it is done."""
    s = get_app_settings(db)
    files = {a.category for a in req.attachments if a.removed_at is None}
    rfq = rfq_required(db, req)
    po = po_required(db, req)
    return {
        "stage": stage(db, req),
        "rfq_required": rfq,
        "po_required": po,
        "rfq_threshold": s.rfq_direct_threshold if req.cost_type == CostType.DIRECT else s.rfq_indirect_threshold,
        "po_threshold": s.po_threshold,
        "vetting": [(c, c in files) for c in VETTING_CATEGORIES],
        "new_vendor_docs": [(c, c in files) for c in NEW_VENDOR_CATEGORIES],
        "has_rfq_file": "RFQ" in files,
        "has_po_file": PO_CATEGORY in files,
        "has_executed_file": "Executed PO" in files,
        "can_review_po": can_review_po(db, req, user),
        "review_group": s.po_review_group.name if s.po_review_group else "",
        "is_rep": user.is_procurement_admin and not req.is_party(user),
    }
