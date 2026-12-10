"""After approval: buyer assignment, ordering checks, receiving, invoices, assets and closeout.

Like app/workflow.py, every function here audits what it changes and queues any email in the
same transaction. Callers commit.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.fmt import qty as fmt_qty
from app.models import (
    NEEDS_JUSTIFICATION,
    NEW_VENDOR_CATEGORIES,
    PO_CATEGORY,
    VETTING_CATEGORIES,
    Asset,
    CompetitionType,
    CostType,
    Invoice,
    InvoiceStatus,
    LineItem,
    NumberCounter,
    PaymentMethod,
    PurchaseRequest,
    Quote,
    Receipt,
    RequestStatus,
    User,
)
from app.workflow import (
    WorkflowError,
    _ref,
    audit,
    check_overrun,
    exceeds_tolerance,
    fiscal_year,
    get_app_settings,
    money,
    next_pr_number,
    now,
    party_emails,
    procurement_emails,
    queue_mail,
    request_url,
    require_admin,
    today,
)

PR_NUMBER_RE = re.compile(r"^\d{3,4}-\d{2}$")

# Statuses where purchasing work happens. During a re-approval of a cost increase the request is
# IN_APPROVAL with resume_status set; receiving and invoicing can carry on meanwhile.
PURCHASING = {RequestStatus.APPROVED, RequestStatus.ORDERED, RequestStatus.RECEIVED}
AFTER_ORDER = {RequestStatus.ORDERED, RequestStatus.RECEIVED}


def _effective_status(req: PurchaseRequest) -> RequestStatus:
    return req.resume_status if req.resume_status is not None else req.status


# --------------------------------------------------------------------------- buyer


def assign_buyer(db: Session, req: PurchaseRequest, admin: User, buyer: User | None) -> None:
    require_admin(admin, req)
    if _effective_status(req) not in PURCHASING:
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
    """What must be true before a request can be marked Ordered."""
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
    v = req.vendor_record
    if v is None:
        problems.append("Choose the vendor from the vendor list (add it under Admin → Vendors if it's new).")
    else:
        if not v.is_active:
            problems.append(f"Vendor {v.name} is inactive.")
        if v.sam_excluded:
            problems.append(f"Vendor {v.name} is marked as EXCLUDED in SAM.gov. Do not order from them.")
        max_age = s.sam_check_max_age_days
        if v.sam_checked_on is None or v.sam_checked_on < today() - timedelta(days=max_age):
            problems.append(
                f"Check {v.name} in SAM.gov for exclusions and record the date on the vendor "
                f"(checks older than {max_age} days don't count)."
            )
        if v.sam_expires_on is None:
            problems.append(
                f"Record {v.name}'s SAM registration expiration date (on the SAM Entity "
                "Information report) under Vendors."
            )
        elif v.sam_expires_on < today():
            problems.append(
                f"{v.name}'s SAM registration expired on {v.sam_expires_on}. They must renew before you can order."
            )
        if not v.business_size.strip():
            problems.append(
                f"Record {v.name}'s business size and socio-economic status (from their Size "
                "and Socio form) under Vendors."
            )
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


# --------------------------------------------------------------------------- receiving


def record_receipt(
    db: Session,
    req: PurchaseRequest,
    user: User,
    quantities: dict[int, Decimal],
    received_on: date,
    note: str = "",
    on_behalf_reason: str = "",
) -> None:
    """The requestor confirms what arrived (negative quantity = returned). An admin may record it
    for them only with a reason. When every line is fully received the request becomes Received."""
    if req.requestor_id != user.id:
        require_admin(user, req)
        if not on_behalf_reason.strip():
            raise WorkflowError("Receipt is confirmed by the requestor. To record it for them, give a reason.")
    if _effective_status(req) not in AFTER_ORDER:
        raise WorkflowError("Receipt can be confirmed once the order has been placed.")
    if received_on > today():
        raise WorkflowError("The received date can't be in the future.")
    lines = {li.id: li for li in req.lines}
    entries = {lid: q for lid, q in quantities.items() if q}
    if not entries:
        raise WorkflowError("Enter the quantity received for at least one line.")
    for lid, qty in entries.items():
        li = lines.get(lid)
        if li is None:
            raise WorkflowError("Unknown line item.")
        new_total = li.received_quantity + qty
        if new_total > li.quantity:
            raise WorkflowError(
                f"Line {li.position}: that would be {fmt_qty(new_total)} received, more than the "
                f"{fmt_qty(li.quantity)} ordered. Ask Procurement if extra items arrived."
            )
        if new_total < 0:
            raise WorkflowError(f"Line {li.position}: you can't return more than was received.")
    for lid, qty in entries.items():
        # Append through the relationships so in-memory totals are current in this transaction.
        req.receipts.append(
            Receipt(
                line=lines[lid],
                quantity=qty,
                received_on=received_on,
                note=note.strip(),
                recorded_by_id=user.id,
                on_behalf_reason=on_behalf_reason.strip(),
            )
        )
    db.flush()
    summary = ", ".join(f"line {lines[lid].position}: {fmt_qty(q)}" for lid, q in entries.items())
    audit(
        db,
        req,
        user,
        "receipt_recorded",
        f"Receipt confirmed ({summary}) on {received_on}",
        note=note,
        on_behalf_reason=on_behalf_reason,
    )
    all_in = all(li.fully_received for li in req.lines)
    target = RequestStatus.RECEIVED if all_in else RequestStatus.ORDERED
    if _effective_status(req) != target:
        if req.resume_status is not None:
            req.resume_status = target
        else:
            req.status = target
        if all_in:
            req.received_at = now()
            to = procurement_emails(db) + ([req.buyer.email] if req.buyer else [])
            queue_mail(
                db,
                to,
                f"Received: {_ref(req)} – {req.title}",
                f"{user.display_name} confirmed everything was received (Receiving Report).\n"
                f"Charged to: {req.charge_label}\n\n{request_url(req)}\n",
            )
        audit(db, req, user, "status_changed", f"Status → {target.value} (receipt)")


# --------------------------------------------------------------------------- invoices


def add_invoice(
    db: Session,
    req: PurchaseRequest,
    admin: User,
    number: str,
    invoice_date: date,
    amount: Decimal,
    note: str = "",
) -> Invoice:
    require_admin(admin, req)
    if _effective_status(req) not in AFTER_ORDER:
        raise WorkflowError("Invoices are recorded after the order is placed.")
    if not number.strip():
        raise WorkflowError("Enter the invoice number (for a card purchase, the receipt or transaction number).")
    if amount == 0:
        raise WorkflowError("Enter the invoice amount (negative for a credit memo or refund).")
    if any(i.invoice_number.strip().lower() == number.strip().lower() for i in req.invoices):
        raise WorkflowError(f"Invoice {number} is already recorded on this request.")
    inv = Invoice(
        invoice_number=number.strip()[:100],
        invoice_date=invoice_date,
        amount=amount,
        note=note.strip(),
        recorded_by_id=admin.id,
    )
    req.invoices.append(inv)
    db.flush()
    kind = "Credit memo" if amount < 0 else "Invoice"
    audit(
        db,
        req,
        admin,
        "invoice_added",
        f"{kind} {inv.invoice_number} for {money(amount)} recorded",
        invoiced_total=req.invoiced_total,
    )
    check_overrun(db, req, admin, f"invoices now total {money(req.invoiced_total)}")
    return inv


def set_invoice_status(
    db: Session,
    req: PurchaseRequest,
    inv: Invoice,
    admin: User,
    status: InvoiceStatus,
    paid_on: date | None,
    reference: str,
    note: str = "",
) -> None:
    require_admin(admin, req)
    if inv.request_id != req.id:
        raise WorkflowError("Unknown invoice.")
    if status == InvoiceStatus.PAID:
        if paid_on is None:
            raise WorkflowError("Enter the date it was paid.")
        if exceeds_tolerance(db, req):
            raise WorkflowError("Don't pay yet: the cost increase over tolerance hasn't been approved.")
    old = inv.status
    inv.status = status
    inv.paid_on = paid_on if status == InvoiceStatus.PAID else None
    inv.payment_reference = reference.strip()[:100]
    if note.strip():
        inv.note = (inv.note + "\n" + note.strip()).strip()
    audit(
        db,
        req,
        admin,
        "invoice_status",
        f"Invoice {inv.invoice_number}: {old.value} → {status.value}",
        paid_on=paid_on,
        reference=reference,
    )


# --------------------------------------------------------------------------- assets


def add_assets(
    db: Session,
    req: PurchaseRequest,
    user: User,
    line: LineItem | None,
    description: str,
    items: list[tuple[str, str]],
    location: str,
    government_property: bool,
) -> int:
    """Record tagged items. items = [(tag_number, serial_number), ...]."""
    if not (req.requestor_id == user.id or user.is_admin):
        raise WorkflowError("The requestor or Procurement records asset tags.")
    if user.is_admin and req.requestor_id != user.id:
        require_admin(user, req)
    if _effective_status(req) not in AFTER_ORDER:
        raise WorkflowError("Asset tags are recorded after the order arrives.")
    if not items:
        raise WorkflowError("Enter at least one tag number (one item per line: tag, serial).")
    existing = {a.tag_number.lower() for a in req.assets}
    for tag, _ in items:
        if not tag:
            raise WorkflowError("Every item needs a tag number.")
        if tag.lower() in existing:
            raise WorkflowError(f"Tag {tag} is already recorded on this request.")
        existing.add(tag.lower())
    desc = description.strip() or (line.description if line else req.title)
    for tag, serial in items:
        req.assets.append(
            Asset(
                line_item_id=line.id if line else None,
                description=desc[:300],
                tag_number=tag[:100],
                serial_number=serial[:100],
                location=location.strip()[:200],
                is_government_property=government_property,
                recorded_by_id=user.id,
            )
        )
    db.flush()
    audit(
        db,
        req,
        user,
        "assets_recorded",
        f"{len(items)} asset tag(s) recorded",
        tags=[t for t, _ in items],
        government_property=government_property,
    )
    return len(items)


def assets_required(req: PurchaseRequest) -> int:
    if not req.requires_assets:
        return 0
    return int(sum((li.quantity for li in req.lines), Decimal("0")))


# --------------------------------------------------------------------------- closeout


def closeout_problems(db: Session, req: PurchaseRequest) -> list[str]:
    problems = []
    for li in req.lines:
        if not li.fully_received:
            problems.append(
                f"Line {li.position}: {fmt_qty(li.received_quantity)} of {fmt_qty(li.quantity)} "
                "received; the requestor must confirm receipt."
            )
    if not req.invoices:
        problems.append("Record the invoice (or the card charge).")
    unpaid = [i.invoice_number for i in req.invoices if i.status != InvoiceStatus.PAID]
    if unpaid:
        problems.append(f"Not yet paid: {', '.join(unpaid)}.")
    if (
        req.invoices
        and req.final_order_amount is not None
        and abs(req.invoiced_total - req.final_order_amount) > Decimal("0.01")
    ):
        problems.append(
            f"Invoiced {money(req.invoiced_total)} doesn't match the final order amount "
            f"{money(req.final_order_amount)}; correct the amount or record a credit memo."
        )
    files = [a for a in req.attachments if a.removed_at is None]
    if po_required(db, req):
        if req.po_executed_on is None or not any(a.category == "Executed PO" for a in files):
            problems.append("Record the date the vendor fully executed the PO and attach it ('Executed PO').")
    elif (
        req.payment_method == PaymentMethod.INVOICE
        and req.po_number.strip()
        and not any(a.category == PO_CATEGORY for a in files)
    ):
        problems.append("Attach the purchase order (file category 'Purchase order').")
    if not any(a.category in ("Invoice", "Receipt / packing slip") for a in files):
        problems.append("Attach the invoice or card receipt.")
    need = assets_required(req)
    if need and len(req.assets) < need:
        problems.append(f"Asset tags: {len(req.assets)} of {need} items recorded.")
    if exceeds_tolerance(db, req):
        problems.append("The cost increase over tolerance was never approved.")
    return problems


def checklist(db: Session, req: PurchaseRequest) -> dict[str, list[str]]:
    """For the detail page: what's still needed to order, and to close."""
    status = _effective_status(req)
    return {
        "order": order_problems(db, req) if status == RequestStatus.APPROVED else [],
        "close": closeout_problems(db, req) if status in AFTER_ORDER else [],
        "advice": order_advice(db, req) if status == RequestStatus.APPROVED else [],
    }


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


def _require_procurement(user: User, req: PurchaseRequest) -> None:
    require_admin(user, req)
    if not user.is_procurement_admin:
        raise WorkflowError("Only a Procurement Rep (procurement admin) can do this.")


def accept(db: Session, req: PurchaseRequest, rep: User, pr_number: str = "") -> None:
    """HR step 6: the Rep has checked the approved PR; assign the PR number and take it on."""
    _require_procurement(rep, req)
    if _effective_status(req) != RequestStatus.APPROVED or req.pr_number:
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
    _require_procurement(rep, req)
    if _effective_status(req) != RequestStatus.APPROVED or req.pr_number or req.resume_status is not None:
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


def _require_working(rep: User, req: PurchaseRequest) -> None:
    _require_procurement(rep, req)
    if _effective_status(req) not in PURCHASING or not req.pr_number:
        raise WorkflowError("Accept the request (assign the PR number) first.")


def assign_rfq_number(db: Session, req: PurchaseRequest, rep: User) -> None:
    _require_working(rep, req)
    if req.rfq_number:
        raise WorkflowError(f"This request already has RFQ {req.rfq_number}.")
    req.rfq_number = _next_number(db, "rfq")
    audit(db, req, rep, "rfq_number", f"RFQ number {req.rfq_number} assigned")


def update_rfq(db: Session, req: PurchaseRequest, rep: User, issued: date | None, due: date | None) -> None:
    _require_working(rep, req)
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
    _require_working(rep, req)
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
    _require_working(rep, req)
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
    _require_working(rep, req)
    if req.po_number.strip():
        raise WorkflowError(f"This request already has PO {req.po_number}.")
    req.po_number = _next_number(db, "po")
    audit(db, req, rep, "po_number", f"PO number {req.po_number} assigned")


def submit_po_for_review(db: Session, req: PurchaseRequest, rep: User) -> None:
    """HR step 14: the draft PO goes to Procurement Management before it is sent to the vendor."""
    _require_working(rep, req)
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
    _require_procurement(rep, req)
    if _effective_status(req) not in AFTER_ORDER and req.status != RequestStatus.CLOSED:
        raise WorkflowError("Mark the request Ordered (PO sent) first.")
    if on > today():
        raise WorkflowError("The execution date can't be in the future.")
    req.po_executed_on = on
    audit(db, req, rep, "po_executed", f"PO {req.po_number} fully executed by the vendor on {on}")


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


def stage(db: Session, req: PurchaseRequest) -> str:
    """Where a request is in Procurement's process, for the tracker (HR step 7)."""
    st = _effective_status(req)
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
