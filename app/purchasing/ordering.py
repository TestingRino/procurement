"""Buyer assignment, the order checklist (HR step 8 vendor due diligence) and marking ordered."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.fmt import qty as fmt_qty
from app.models import (
    NEEDS_JUSTIFICATION,
    NEW_VENDOR_CATEGORIES,
    VETTING_CATEGORIES,
    CostType,
    PurchaseRequest,
    RequestStatus,
    User,
    Vendor,
)
from app.purchasing.common import PURCHASING, effective_status
from app.purchasing.procedure import po_required, rfq_required
from app.workflow import (
    WorkflowError,
    _ref,
    audit,
    exceeds_tolerance,
    get_app_settings,
    money,
    now,
    queue_mail,
    request_url,
    require_admin,
    today,
)

# --------------------------------------------------------------------------- buyer


def assign_buyer(db: Session, req: PurchaseRequest, admin: User, buyer: User | None) -> None:
    require_admin(admin, req)
    if effective_status(req) not in PURCHASING:
        raise WorkflowError("A buyer can be assigned once the request is approved.")
    if buyer is not None and (not buyer.is_admin or req.is_party(buyer)):
        raise WorkflowError("The buyer must be a Procurement/Finance admin and not the requestor.")
    before = req.buyer.display_name if req.buyer else "nobody"
    req.buyer = buyer
    audit(
        db, req, admin, "buyer_assigned", f"Buyer changed from {before} to {buyer.display_name if buyer else 'nobody'}"
    )
    if buyer is not None and buyer.id != admin.id:
        queue_mail(
            db,
            [buyer.email],
            f"Assigned to you: {_ref(req)} – {req.title}",
            f"{admin.display_name} assigned you as buyer.\n\n{request_url(req)}\n",
        )


# --------------------------------------------------------------------------- ordering


def order_problems(db: Session, req: PurchaseRequest) -> list[str]:
    """What must be true before a request can be marked Ordered (SAM.gov results last)."""
    hard, sam = order_blockers(db, req)
    return hard + sam


def order_blockers(db: Session, req: PurchaseRequest) -> tuple[list[str], list[str]]:
    """(problems that always block ordering, SAM.gov results that block unless overridden with a reason)."""
    marks = [] if get_settings().pilot_order_override else _sam_marks(req)
    return _hard_problems(db, req) + marks, sam_problems(req)


def sam_problems(req: PurchaseRequest) -> list[str]:
    """The chosen vendor's SAM.gov results that need an override to order; the override is audited. During
    the pilot (PT_PILOT_ORDER_OVERRIDE, on by default) that includes a vendor marked excluded or with an
    expired registration; with it off, those always block and only Flag and Review can be overridden."""
    marks = _sam_marks(req) if get_settings().pilot_order_override else []
    v = req.vendor_record
    if v is not None and v.sam_result in ("Flag", "Review"):
        marks.append(f"SAM.gov check of {v.name}: {v.sam_result}. " + "; ".join(v.sam_reasons.splitlines()) + ".")
    return marks


def _sam_marks(req: PurchaseRequest) -> list[str]:
    v = req.vendor_record
    if v is None:
        return []
    out = []
    if v.sam_excluded:
        out.append(f"Vendor {v.name} is marked as EXCLUDED in SAM.gov. Do not order from them.")
    if v.sam_expires_on is not None and v.sam_expires_on < today():
        out.append(f"{v.name}'s SAM registration expired on {v.sam_expires_on}. They must renew before you can order.")
    return out


def _vendor_problems(v: Vendor | None, max_age: int) -> list[str]:
    if v is None:
        return ["Choose the vendor from the vendor list (add it under Admin → Vendors if it's new)."]
    out = [f"Vendor {v.name} is inactive."] if not v.is_active else []
    if v.sam_checked_on is None or v.sam_checked_on < today() - timedelta(days=max_age):
        out.append(
            f"Check {v.name} in SAM.gov (Admin → Vendors → Check SAM.gov, or by hand and record the date) "
            f"for exclusions; checks older than {max_age} days don't count."
        )
    if v.sam_expires_on is None:
        out.append(
            f"Record {v.name}'s SAM registration expiration date (on the SAM Entity Information report) under Vendors."
        )
    if not v.business_size.strip():
        out.append(
            f"Record {v.name}'s business size and socio-economic status (from their Size and Socio form) under Vendors."
        )
    return out


def _hard_problems(db: Session, req: PurchaseRequest) -> list[str]:
    s = get_app_settings(db)
    problems = []
    if not req.pr_number:
        problems.append("A Procurement Rep must accept the request first (this assigns the PR number).")
    if exceeds_tolerance(db, req):
        problems.append(
            f"The cost is more than {fmt_qty(s.overrun_tolerance_pct)}% over the approved amount and "
            "the increase hasn't been approved; bring it back within tolerance first."
        )
    if po_required(db, req):
        if not req.po_number.strip():
            problems.append(f"At {money(s.po_threshold or Decimal(0))} and over a PO is needed: get a PO number.")
        if req.po_review_state != "approved":
            problems.append(
                "Procurement Management must approve the draft PO before it is sent "
                "(attach it as 'Purchase order' and send it for review)."
            )
    elif not (req.po_number.strip() or req.order_method.strip()):
        problems.append("Enter how it will be ordered (online, P-card, PO form…) or a PO number.")
    if req.final_order_amount is None:
        problems.append("Enter the final order amount.")
    if req.payment_method is None:
        problems.append("Choose the payment method (invoice/AP or purchase card).")
    problems += _vendor_problems(req.vendor_record, s.sam_check_max_age_days)
    files = {a.category for a in req.attachments if a.removed_at is None}
    missing = [c for c in VETTING_CATEGORIES if c not in files]
    if missing:
        problems.append("Vendor due diligence: attach " + ", ".join(f"'{c}'" for c in missing) + ".")
    if rfq_required(db, req):
        if not req.rfq_number:
            problems.append(
                "An RFQ is needed (no sole-source justification and over the RFQ threshold): get "
                "an RFQ number and attach the RFQ."
            )
        else:
            if req.rfq_issued_on is None:
                problems.append("Record the date the RFQ was sent to vendors.")
            if "RFQ" not in files:
                problems.append("Attach the RFQ (file category 'RFQ').")
            if not req.quotes:
                problems.append("Record the quotes received (Summary of quotes).")
        if req.quotes and not any(q.selected for q in req.quotes):
            problems.append("Mark the selected quote, and who (Technical Lead) confirmed it.")
        elif req.quotes and not req.selection_confirmed_by.strip():
            problems.append("Record the Technical Lead who confirmed the selected bidder.")
    if req.competition_type is None:
        problems.append("Record how the vendor was chosen (competition).")
    elif req.competition_type in NEEDS_JUSTIFICATION and not req.sole_source_justification.strip():
        problems.append("A sole-source / brand-name justification is required.")
    if (
        s.price_analysis_threshold is not None
        and req.approval_amount > s.price_analysis_threshold
        and not req.price_reasonableness.strip()
    ):
        problems.append(
            f"Over {money(s.price_analysis_threshold)}: write the price-reasonableness note "
            "(how you know the price is fair: quotes compared, catalog/GSA price, prior purchases)."
        )
    if req.cost_type == CostType.DIRECT and not req.flowdowns_confirmed:
        problems.append("Confirm the prime contract flowdown clauses (and DPAS rating, if any) are on the PO.")
    return problems


def on_ordered(db: Session, req: PurchaseRequest, admin: User) -> None:
    """Called by workflow.set_status when the request becomes Ordered."""
    v = req.vendor_record
    if v is not None:
        req.vendor = v.name
        req.business_size = v.business_size
    if req.buyer is None:
        req.buyer = admin
    if req.po_number and req.po_sent_on is None:
        req.po_sent_on = today()  # HR step 14: the approved PO goes to the vendor when it's ordered
    req.ordered_at = now()


def order_advice(db: Session, req: PurchaseRequest) -> list[str]:
    """Recommended but not blocking (HR step 8: 'may be requested')."""
    v = req.vendor_record
    if v is None:
        return []
    prior = db.scalar(
        select(PurchaseRequest.id)
        .where(
            PurchaseRequest.vendor_id == v.id,
            PurchaseRequest.id != req.id,
            PurchaseRequest.status.in_([RequestStatus.ORDERED, RequestStatus.RECEIVED, RequestStatus.CLOSED]),
        )
        .limit(1)
    )
    if prior is not None:
        return []
    files = {a.category for a in req.attachments if a.removed_at is None}
    missing = [c for c in NEW_VENDOR_CATEGORIES if c not in files]
    if not missing:
        return []
    return [f"{v.name} is a new vendor: ask them for a " + " and a ".join(missing) + " and attach them."]
