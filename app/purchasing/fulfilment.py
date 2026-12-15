"""After the order: receipts, invoices, assets and the closeout checklist."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy.orm import Session

from app.fmt import qty as fmt_qty
from app.models import (
    PO_CATEGORY,
    Asset,
    Invoice,
    InvoiceStatus,
    LineItem,
    PaymentMethod,
    PurchaseRequest,
    Receipt,
    RequestStatus,
    User,
)
from app.purchasing.common import AFTER_ORDER, effective_status, require_not_orderer
from app.purchasing.procedure import po_required
from app.workflow import (
    WorkflowError,
    _ref,
    audit,
    check_overrun,
    exceeds_tolerance,
    money,
    now,
    procurement_emails,
    queue_mail,
    request_url,
    require_admin,
    today,
)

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
        require_not_orderer(db, req, user, "record the receipt for the requestor")
    if effective_status(req) not in AFTER_ORDER:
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
    if effective_status(req) != target:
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
    if effective_status(req) not in AFTER_ORDER:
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
        require_not_orderer(db, req, admin, "mark the invoice paid")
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
    if effective_status(req) not in AFTER_ORDER:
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
