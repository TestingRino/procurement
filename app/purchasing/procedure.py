"""HR procedure steps 6-15: PR number, RFQ, quotes, PO number, PO review and execution."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    NEEDS_JUSTIFICATION,
    PO_CATEGORY,
    CompetitionType,
    CostType,
    NumberCounter,
    PurchaseRequest,
    Quote,
    RequestStatus,
    User,
)
from app.purchasing.common import AFTER_ORDER, PR_NUMBER_RE, PURCHASING, effective_status
from app.workflow import (
    WorkflowError,
    _ref,
    audit,
    fiscal_year,
    get_app_settings,
    money,
    next_pr_number,
    now,
    party_emails,
    queue_mail,
    request_url,
    require_admin,
    today,
)

# --------------------------------------------------------------------------- HR procedure steps 6-15
#
# 6  Rep checks the approved PR, assigns the PR number (or returns it).   accept / return_to_requestor
# 8  Vendor due diligence: SAM reports, Size and Socio form (+ W-9 and     order_problems / order_advice
#    Vendor Profile for new vendors).
# 9  RFQ when Direct >= $5,000 or Indirect >= $10,000 without a           rfq_required / assign_rfq_number
#    sole-source justification.
# 11 Summary of quotes; 12 Technical Lead confirms the selected bidder.   add_quote / select_quote
# 12 PO number when >= $10,000.                                            po_required / assign_po_number
# 14 Draft PO reviewed by Procurement Management before it is sent.       submit_po_for_review / review_po
# 15 Vendor fully executes the PO.                                         record_po_executed


def require_procurement(user: User, req: PurchaseRequest) -> None:
    require_admin(user, req)
    if not user.is_procurement_admin:
        raise WorkflowError("Only a Procurement Rep (procurement admin) can do this.")


def accept(db: Session, req: PurchaseRequest, rep: User, pr_number: str = "") -> None:
    """HR step 6: the Rep has checked the approved PR; assign the PR number and take it on."""
    require_procurement(rep, req)
    if effective_status(req) != RequestStatus.APPROVED or req.pr_number:
        raise WorkflowError("Only an approved request that has no PR number yet can be accepted.")
    pr_number = pr_number.strip()
    if pr_number:
        if not PR_NUMBER_RE.match(pr_number):
            raise WorkflowError("PR numbers look like 012-27 (sequence, dash, 2-digit fiscal year).")
        if db.scalar(select(PurchaseRequest.id).where(PurchaseRequest.pr_number == pr_number)):
            raise WorkflowError(f"PR {pr_number} is already used. Leave it blank to get the next number.")
    req.pr_number = pr_number or next_pr_number(db, now())
    req.accepted_at = now()
    if req.buyer is None:
        req.buyer = rep
    audit(db, req, rep, "accepted", f"Accepted by {rep.display_name}; PR number {req.pr_number} assigned")
    queue_mail(
        db,
        party_emails(req),
        f"PR {req.pr_number} assigned: {req.title}",
        f"Procurement has accepted your request. Its PR number is {req.pr_number} and "
        f"{req.buyer.display_name} is the Procurement Rep working it.\n\n{request_url(req)}\n",
    )


def return_to_requestor(db: Session, req: PurchaseRequest, rep: User, comment: str) -> None:
    """HR step 6, when the PR isn't accurate: send it back; approvals run again after resubmission."""
    require_procurement(rep, req)
    if effective_status(req) != RequestStatus.APPROVED or req.pr_number or req.resume_status is not None:
        raise WorkflowError("Only an approved request that hasn't been accepted can be returned.")
    if not comment.strip():
        raise WorkflowError("Say what needs fixing, so the requestor knows what to change.")
    req.status = RequestStatus.RETURNED
    audit(db, req, rep, "procurement_returned", "Returned to the requestor by Procurement", comment=comment)
    queue_mail(
        db,
        party_emails(req),
        f"{_ref(req)} returned by Procurement: {req.title}",
        f"{rep.display_name} (Procurement) returned your request for changes.\n\nComment: {comment}\n\n"
        f"Fix it and submit it again; approvals will run again.\n\n{request_url(req)}\n",
    )


def rfq_required(db: Session, req: PurchaseRequest) -> bool:
    """HR step 9: Direct at or over $5,000 or Indirect at or over $10,000 (configurable), unless a
    sole-source / brand-name justification was provided or it's bought on an existing agreement."""
    if req.competition_type in NEEDS_JUSTIFICATION and req.sole_source_justification.strip():
        return False
    if req.competition_type == CompetitionType.EXISTING_AGREEMENT:
        return False
    s = get_app_settings(db)
    limit = s.rfq_direct_threshold if req.cost_type == CostType.DIRECT else s.rfq_indirect_threshold
    return limit is not None and req.approval_amount >= limit


def po_required(db: Session, req: PurchaseRequest) -> bool:
    """HR step 12: a PO number (and PO form, reviewed by Procurement Management) at $10,000 and over."""
    limit = get_app_settings(db).po_threshold
    amount = req.final_order_amount if req.final_order_amount is not None else req.approval_amount
    return limit is not None and amount >= limit


def _next_number(db: Session, kind: str) -> str:
    """RFQ and PO numbers: 4-digit fiscal year and a sequence, e.g. 2027-002."""
    fy = fiscal_year(now(), get_app_settings(db).fiscal_year_start_month)
    c = db.execute(
        select(NumberCounter).where(NumberCounter.kind == kind, NumberCounter.fiscal_year == fy).with_for_update()
    ).scalar_one_or_none()
    if c is None:
        c = NumberCounter(kind=kind, fiscal_year=fy, next_value=1)
        db.add(c)
    value = c.next_value
    c.next_value = value + 1
    db.flush()
    return f"{fy}-{value:03d}"


def require_working(rep: User, req: PurchaseRequest) -> None:
    require_procurement(rep, req)
    if effective_status(req) not in PURCHASING or not req.pr_number:
        raise WorkflowError("Accept the request (assign the PR number) first.")


def assign_rfq_number(db: Session, req: PurchaseRequest, rep: User) -> None:
    require_working(rep, req)
    if req.rfq_number:
        raise WorkflowError(f"This request already has RFQ {req.rfq_number}.")
    req.rfq_number = _next_number(db, "rfq")
    audit(db, req, rep, "rfq_number", f"RFQ number {req.rfq_number} assigned")


def update_rfq(db: Session, req: PurchaseRequest, rep: User, issued: date | None, due: date | None) -> None:
    require_working(rep, req)
    if not req.rfq_number:
        raise WorkflowError("Get an RFQ number first.")
    if issued and due and due < issued:
        raise WorkflowError("Quotes can't be due before the RFQ is sent.")
    req.rfq_issued_on, req.rfq_due_on = issued, due
    audit(db, req, rep, "rfq_updated", f"RFQ {req.rfq_number}: sent {issued or '—'}, quotes due {due or '—'}")


def add_quote(
    db: Session,
    req: PurchaseRequest,
    rep: User,
    vendor_name: str,
    amount: Decimal,
    received_on: date | None,
    notes: str = "",
) -> Quote:
    """HR step 11: one row of the Summary of Quotes."""
    require_working(rep, req)
    if not vendor_name.strip():
        raise WorkflowError("Enter the vendor's name.")
    if amount < 0:
        raise WorkflowError("The quote amount can't be negative.")
    q = Quote(
        vendor_name=vendor_name.strip()[:200],
        amount=amount,
        received_on=received_on,
        notes=notes.strip(),
        recorded_by_id=rep.id,
    )
    req.quotes.append(q)
    db.flush()
    audit(db, req, rep, "quote_added", f"Quote from {q.vendor_name}: {money(amount)}", received_on=received_on)
    return q


def select_quote(
    db: Session, req: PurchaseRequest, rep: User, quote_id: int, confirmed_by: str, confirmed_on: date | None
) -> None:
    """HR step 12: the Technical Lead confirmed the selected bidder."""
    require_working(rep, req)
    q = next((q for q in req.quotes if q.id == quote_id), None)
    if q is None:
        raise WorkflowError("Choose one of the recorded quotes.")
    if not confirmed_by.strip():
        raise WorkflowError("Enter the Technical Lead who confirmed the selection.")
    for other in req.quotes:
        other.selected = other.id == q.id
    req.selection_confirmed_by = confirmed_by.strip()[:200]
    req.selection_confirmed_on = confirmed_on or today()
    if req.final_order_amount is None:
        req.final_order_amount = q.amount
    audit(
        db,
        req,
        rep,
        "quote_selected",
        f"Selected {q.vendor_name} ({money(q.amount)}); confirmed by "
        f"{req.selection_confirmed_by} on {req.selection_confirmed_on}",
    )


def assign_po_number(db: Session, req: PurchaseRequest, rep: User) -> None:
    require_working(rep, req)
    if req.po_number.strip():
        raise WorkflowError(f"This request already has PO {req.po_number}.")
    req.po_number = _next_number(db, "po")
    audit(db, req, rep, "po_number", f"PO number {req.po_number} assigned")


def submit_po_for_review(db: Session, req: PurchaseRequest, rep: User) -> None:
    """HR step 14: the draft PO goes to Procurement Management before it is sent to the vendor."""
    require_working(rep, req)
    if not req.po_number.strip():
        raise WorkflowError("Get a PO number first.")
    if not any(a.category == PO_CATEGORY and a.removed_at is None for a in req.attachments):
        raise WorkflowError("Attach the draft PO (file category 'Purchase order') first.")
    s = get_app_settings(db)
    reviewers = _po_reviewers(db, req, rep)
    if not reviewers:
        raise WorkflowError(
            "No one can review this PO: set the Procurement Management group under Admin → "
            "Routing, with at least one member other than you."
        )
    req.po_review_state = "pending"
    req.po_prepared_by = rep
    req.po_reviewed_by, req.po_reviewed_at, req.po_review_comment = None, None, ""
    audit(db, req, rep, "po_review_requested", f"Draft PO {req.po_number} sent for Procurement Management review")
    queue_mail(
        db,
        [u.email for u in reviewers],
        f"PO review needed: PO {req.po_number} for {_ref(req)}",
        f"{rep.display_name} prepared PO {req.po_number} ({req.title}, "
        f"{money(req.final_order_amount or req.approval_amount)}). Please review the draft before it "
        f"goes to the vendor.\n\nGroup: {s.po_review_group.name if s.po_review_group else ''}\n\n"
        f"{request_url(req)}\n",
    )


def _po_reviewers(db: Session, req: PurchaseRequest, preparer: User | None) -> list[User]:
    g = get_app_settings(db).po_review_group
    if g is None or not g.is_active:
        return []
    # The review screens are admin-only, so only procurement admins in the group can actually review.
    return [
        u
        for u in g.members
        if u.is_active and u.is_procurement_admin and not req.is_party(u) and (preparer is None or u.id != preparer.id)
    ]


def can_review_po(db: Session, req: PurchaseRequest, user: User) -> bool:
    return req.po_review_state == "pending" and user in _po_reviewers(db, req, req.po_prepared_by)


def review_po(db: Session, req: PurchaseRequest, reviewer: User, decision: str, comment: str) -> None:
    if not can_review_po(db, req, reviewer):
        raise WorkflowError(
            "Only a member of the Procurement Management group, other than the Rep who prepared it, can review this PO."
        )
    if decision not in ("approve", "return"):
        raise WorkflowError("Unknown decision.")
    if decision == "return" and not comment.strip():
        raise WorkflowError("Say what needs changing on the PO.")
    req.po_review_state = "approved" if decision == "approve" else "returned"
    req.po_reviewed_by, req.po_reviewed_at, req.po_review_comment = reviewer, now(), comment.strip()
    verb = "approved" if decision == "approve" else "returned for changes"
    audit(db, req, reviewer, f"po_{decision}", f"Draft PO {req.po_number} {verb}", comment=comment)
    to = [req.po_prepared_by.email] if req.po_prepared_by else []
    queue_mail(
        db,
        to,
        f"PO {req.po_number} {verb}: {_ref(req)}",
        f"{reviewer.display_name} {verb} the draft PO.{(' Comment: ' + comment) if comment else ''}\n\n"
        + (
            "Next: send it to the vendor and mark the request Ordered."
            if decision == "approve"
            else "Update the PO, attach the new version and send it for review again."
        )
        + f"\n\n{request_url(req)}\n",
    )


def record_po_executed(db: Session, req: PurchaseRequest, rep: User, on: date) -> None:
    """HR step 15: the vendor countersigned (fully executed) the PO."""
    require_procurement(rep, req)
    if effective_status(req) not in AFTER_ORDER and req.status != RequestStatus.CLOSED:
        raise WorkflowError("Mark the request Ordered (PO sent) first.")
    if on > today():
        raise WorkflowError("The execution date can't be in the future.")
    req.po_executed_on = on
    audit(db, req, rep, "po_executed", f"PO {req.po_number} fully executed by the vendor on {on}")
