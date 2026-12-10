"""Example purchase requests in every stage, for staging and demos (never production).

Everything is created through the app's own workflow functions, so each request has a real
approval chain and audit history. Fictional people (example.com), vendors and PO numbers only.
Loading is skipped when demo requests already exist, so it is safe to run at every start.
"""

from __future__ import annotations

import csv
import hashlib
import io
import secrets
import struct
import zlib
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import history_import as hi
from app import purchasing as pu
from app import workflow as wf
from app.config import get_settings
from app.demo import create_demo_users
from app.importer import read_table
from app.models import (
    PHOTO_CATEGORY,
    Account,
    Attachment,
    CompetitionType,
    CostType,
    InvoiceStatus,
    LineItem,
    Location,
    Note,
    PaymentMethod,
    Project,
    PurchaseCategory,
    PurchaseRequest,
    RequestStatus,
    StepState,
    User,
    Vendor,
)
from app.seed import seed

# Marks the demo set: if this vendor exists, the demo data was already loaded.
MARKER_UEI = "DEMOFRMWK001"


def _png(w: int, h: int, c1: tuple[int, int, int], c2: tuple[int, int, int]) -> bytes:
    """A small checkerboard PNG, so the photo strips have something to show."""
    rows = b"".join(
        b"\x00" + b"".join(bytes(c1 if (x // 16 + y // 16) % 2 else c2) for x in range(w)) for y in range(h)
    )

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def _attach(
    db: Session, req: PurchaseRequest, user: User, name: str, data: bytes, category: str, line: LineItem | None = None
) -> None:
    s = get_settings()
    s.upload_dir.mkdir(parents=True, exist_ok=True)
    key = secrets.token_hex(16)
    (s.upload_dir / key).write_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    ctype = "image/png" if name.endswith(".png") else "application/pdf"
    db.add(
        Attachment(
            request_id=req.id,
            line_item_id=line.id if line else None,
            category=category,
            filename=name,
            content_type=ctype,
            size_bytes=len(data),
            sha256=sha,
            storage_key=key,
            uploaded_by_id=user.id,
        )
    )
    wf.audit(db, req, user, "file_uploaded", f"Uploaded {name} ({category})", sha256=sha, size=len(data))


def create_demo_requests(db: Session) -> list[str]:
    if db.scalar(select(Vendor).where(Vendor.uei == MARKER_UEI)):
        return ["demo requests already present"]
    seed(db)
    create_demo_users(db)
    users = {u.email.split("@")[0]: u for u in db.scalars(select(User).where(User.email.like("%@example.com"))).all()}

    def one(model, name):  # type: ignore[no-untyped-def]
        obj = db.scalar(select(model).where(model.name == name))
        if obj is None:
            raise RuntimeError(f"Demo data needs the starting {model.__name__} '{name}'. Run `python -m app.cli seed`.")
        return obj

    locations = db.scalars(select(Location).order_by(Location.id)).all()
    sda = one(Project, "SDA - Fusion")
    sda.prime_contract = sda.prime_contract or "FA8750-24-C-0117"
    sda.dpas_rating = sda.dpas_rating or "DO-A7"
    sda.flowdown_clauses = sda.flowdown_clauses or (
        "52.204-21 Basic Safeguarding; 252.204-7012 Safeguarding CDI; 52.204-25 (Section 889)"
    )
    settings = wf.get_app_settings(db)
    if settings.threshold_amount is None:
        settings.threshold_amount = Decimal("25000")

    vendors = {}
    for name, uei, size in [
        ("Framework Computer", MARKER_UEI, "SB"),
        ("CDW Government", "DEMOCDWG0002", "LB"),
        ("Insight Public Sector", "DEMOINSP0003", "LB"),
        ("Bossier Office Supply", "DEMOBOSS0004", "WOSB"),
    ]:
        v = db.scalar(select(Vendor).where(Vendor.name == name))
        if v is None:
            v = Vendor(
                name=name,
                uei=uei,
                business_size=size,
                sam_checked_on=date.today() - timedelta(days=3),
                sam_expires_on=date.today() + timedelta(days=250),
            )
            db.add(v)
        vendors[name] = v
    db.flush()

    def make(
        title,
        who,
        ct,
        account,
        lines,
        category,
        project=None,
        need=21,  # type: ignore[no-untyped-def]
        comp=CompetitionType.COMPETED,
        quotes=3,
        just="",
        services=False,
        location=0,
    ):
        r = PurchaseRequest(
            title=title,
            requestor=who,
            cost_type=ct,
            account=one(Account, account),
            project=project,
            location=None if services else locations[min(location, len(locations) - 1)],
            need_by_date=date.today() + timedelta(days=need),
            category=one(PurchaseCategory, category),
            competition_type=comp,
            quotes_received=quotes if comp == CompetitionType.COMPETED else None,
            sole_source_justification=just,
            is_services=services,
            deliver_to_poc=who.display_name,
        )
        if services:
            r.pop_start, r.pop_end = date.today() + timedelta(days=14), date.today() + timedelta(days=380)
        for i, (desc, qty, uom, price, vendor) in enumerate(lines, 1):
            r.lines.append(
                LineItem(
                    position=i,
                    description=desc,
                    quantity=Decimal(qty),
                    unit_of_measure=uom,
                    unit_price=Decimal(price),
                    vendor=vendor,
                )
            )
        db.add(r)
        db.flush()
        wf.audit(db, r, who, "created", "Draft created (demo data)")
        return r

    def approve(r, *names):  # type: ignore[no-untyped-def]
        for n in names:
            step = next(s for s in sorted(r.current_steps, key=lambda s: s.sequence) if s.state == StepState.PENDING)
            wf.decide(db, r, step, users[n], "approve", "")

    quote = b"%PDF-1.4\n% Example quote for demo data\n"
    rep, manager = users["buyer"], users["buyer2"]

    def vet(r, vendor):  # type: ignore[no-untyped-def]
        """HR steps 6 and 8: Rep accepts (PR number) and files the vendor due-diligence documents."""
        pu.accept(db, r, rep)
        r.vendor_record = vendors[vendor]
        for cat in ("SAM entity report", "SAM exclusions report", "Size and socio form"):
            _attach(db, r, rep, f"{cat.lower().replace(' ', '-')}.pdf", quote, cat)

    def order(r, vendor, amount=None):  # type: ignore[no-untyped-def]
        """HR steps 6-15 in order, through the app's own functions."""
        vet(r, vendor)
        r.final_order_amount = Decimal(amount) if amount else r.total
        r.payment_method, r.flowdowns_confirmed = PaymentMethod.INVOICE, True
        r.price_reasonableness = "Compared 3 quotes (attached); lowest compliant price."
        if pu.po_required(db, r):
            pu.assign_po_number(db, r, rep)
            _attach(db, r, rep, f"PO-{r.po_number}-draft.pdf", quote, "Purchase order")
            pu.submit_po_for_review(db, r, rep)
            pu.review_po(db, r, manager, "approve", "")
            r.order_method = "PO Form"
        else:
            r.order_method = "Online"
        wf.set_status(db, r, rep, RequestStatus.ORDERED, "")
        if r.po_number:
            _attach(db, r, rep, f"PO-{r.po_number}-executed.pdf", quote, "Executed PO")
            pu.record_po_executed(db, r, rep, date.today())

    # 1. Closed: office supplies (indirect), received, invoiced and paid.
    r1 = make(
        "Toner and paper restock",
        users["requestor"],
        CostType.INDIRECT,
        "G&A Office Supplies",
        [
            ("HP 58A toner", "6", "EA", "142.50", "Bossier Office Supply"),
            ("Copy paper, 10-ream case", "4", "CS", "54.99", "Bossier Office Supply"),
        ],
        "Office supplies",
        need=7,
    )
    wf.submit(db, r1, users["requestor"])
    approve(r1, "hr", "finance")
    order(r1, "Bossier Office Supply")
    pu.record_receipt(db, r1, users["requestor"], {li.id: li.quantity for li in r1.lines}, date.today())
    inv = pu.add_invoice(db, r1, users["buyer"], "BOS-44120", date.today(), r1.final_order_amount)
    pu.set_invoice_status(db, r1, inv, users["finance"], InvoiceStatus.PAID, date.today(), "ACH 20391")
    wf.set_status(db, r1, users["finance"], RequestStatus.CLOSED, "Demo: files kept in shared drive", override=True)

    # 2. Ordered, partly received: laptops (direct, IT review, asset-tagged, small overrun).
    r2 = make(
        "16 Framework laptops for SDA lab",
        users["projlead"],
        CostType.DIRECT,
        "Direct Equipment",
        [
            ("Framework Laptop 13, 32GB / 1TB", "16", "EA", "4533.00", "Framework Computer"),
            ("USB-C docking station", "16", "EA", "289.00", "Framework Computer"),
        ],
        "IT hardware",
        project=sda,
        comp=CompetitionType.SOLE_SOURCE,
        just="Must match the existing Framework fleet for spares, imaging and repairability.",
    )
    r2.submitted_by = users["requestor"]
    _attach(db, r2, users["projlead"], "framework-quote.pdf", quote, "Quote")
    _attach(
        db,
        r2,
        users["projlead"],
        "laptop-front.png",
        _png(160, 120, (60, 110, 170), (220, 228, 238)),
        PHOTO_CATEGORY,
        r2.lines[0],
    )
    _attach(
        db,
        r2,
        users["projlead"],
        "laptop-ports.png",
        _png(160, 120, (40, 60, 90), (200, 210, 225)),
        PHOTO_CATEGORY,
        r2.lines[0],
    )
    _attach(
        db,
        r2,
        users["projlead"],
        "dock.png",
        _png(160, 120, (170, 90, 40), (240, 225, 205)),
        PHOTO_CATEGORY,
        r2.lines[1],
    )
    wf.submit(db, r2, users["requestor"])
    lead_step = next(s for s in r2.current_steps if s.label == "Project Lead")  # the requestor is the lead
    wf.reassign_step(db, r2, lead_step, users["buyer"], users["hr"], None, "Requestor is the Project Lead")
    approve(r2, "itsec", "hr", "proglead", "finance", "exec")
    order(r2, "Framework Computer", amount=str(r2.total + Decimal("3704.95")))
    pu.record_receipt(db, r2, users["projlead"], {r2.lines[0].id: Decimal("10")}, date.today(), note="6 on backorder")
    pu.add_assets(
        db,
        r2,
        users["projlead"],
        r2.lines[0],
        "",
        [(f"ST-{1000 + i}", f"FW13-A{100 + i}") for i in range(10)],
        "Shreveport lab 2",
        True,
    )
    db.add(Note(request_id=r2.id, author_id=users["buyer"].id, body="Vendor confirmed remaining 6 ship by the 20th."))

    # 3. Approved, waiting for a Procurement Rep to accept it and assign the PR number.
    r3 = make(
        "Adobe Acrobat Pro licenses (annual)",
        users["requestor"],
        CostType.INDIRECT,
        "OH-B Software Licensing Fees (Remote)",
        [("Acrobat Pro, annual seat", "5", "EA", "239.88", "Insight Public Sector")],
        "Software / SaaS / cloud service",
        comp=CompetitionType.EXISTING_AGREEMENT,
        need=10,
    )
    wf.submit(db, r3, users["requestor"])
    approve(r3, "itsec2", "hr", "finance")

    # 4. In approval, waiting on the Program Lead.
    r4 = make(
        "Spectrum analyzer rental, 3 months",
        users["requestor"],
        CostType.DIRECT,
        "Direct ODC",
        [("Keysight N9020B rental", "3", "MO", "2150.00", "")],
        "Equipment (non-IT)",
        project=sda,
        need=30,
    )
    _attach(
        db,
        r4,
        users["requestor"],
        "analyzer.png",
        _png(160, 120, (40, 130, 90), (215, 235, 222)),
        PHOTO_CATEGORY,
        r4.lines[0],
    )
    wf.submit(db, r4, users["requestor"])
    approve(r4, "projlead")

    # 5. In approval, IT / Security review pending.
    r5 = make(
        "Network switches for COS facility",
        users["exec"],
        CostType.INDIRECT,
        "OH-A Accountable Assets",
        [
            ("Cisco Catalyst 9200L 48-port", "2", "EA", "6890.00", "CDW Government"),
            ("SFP+ modules", "8", "EA", "185.00", "CDW Government"),
        ],
        "IT hardware",
        need=45,
        location=1,
    )
    wf.submit(db, r5, users["exec"])

    # 6. Needs an approver: over everyone's approval limit in the HR / Executive group.
    r6 = make(
        "Conference booth, Space Symposium",
        users["requestor"],
        CostType.INDIRECT,
        "Unallowable - Employee Morale Exp",
        [("10x10 booth package", "1", "LOT", "18500.00", "")],
        "Training / conference / events",
        comp=CompetitionType.SOLE_SOURCE,
        just="Only the event organizer sells booth space at this venue.",
        need=60,
    )
    saved = (users["hr"].approval_limit, users["exec"].approval_limit)
    users["hr"].approval_limit = users["exec"].approval_limit = Decimal("15000")
    wf.submit(db, r6, users["requestor"])
    users["hr"].approval_limit, users["exec"].approval_limit = saved

    # 7. Returned to the requestor for changes.
    r7 = make(
        "Annual calibration services",
        users["requestor"],
        CostType.DIRECT,
        "Direct ODC",
        [("Calibration of bench instruments", "1", "LOT", "8400.00", "")],
        "Services / subcontract",
        project=sda,
        services=True,
    )
    wf.submit(db, r7, users["requestor"])
    approve(r7, "projlead")
    step = next(s for s in r7.current_steps if s.state == StepState.PENDING)
    wf.decide(db, r7, step, users["proglead"], "return", "Please attach the vendor's scope of work and a second quote.")

    # 8. Draft, not yet submitted.
    make(
        "Whiteboards for training room",
        users["requestor"],
        CostType.INDIRECT,
        "G&A Office Supplies",
        [("Magnetic whiteboard 6x4", "2", "EA", "389.00", "")],
        "Office supplies",
    )

    # 9. Accepted, RFQ out and two quotes in, waiting on the Technical Lead's pick (HR steps 9-12).
    r9 = make(
        "Conference room AV upgrade",
        users["requestor"],
        CostType.INDIRECT,
        "OH-A Accountable Assets",
        [
            ("85-inch display with wall mount", "2", "EA", "4200.00", ""),
            ("Ceiling microphone array", "1", "EA", "3900.00", ""),
            ("Installation", "1", "LOT", "2600.00", ""),
        ],
        "Equipment (non-IT)",
        need=40,
    )
    wf.submit(db, r9, users["requestor"])
    approve(r9, "hr", "finance")
    vet(r9, "CDW Government")
    pu.assign_rfq_number(db, r9, rep)
    _attach(db, r9, rep, f"RFQ-{r9.rfq_number}.pdf", quote, "RFQ")
    pu.update_rfq(db, r9, rep, date.today() - timedelta(days=6), date.today() - timedelta(days=1))
    pu.add_quote(db, r9, rep, "CDW Government", Decimal("14480.00"), date.today() - timedelta(days=2))
    pu.add_quote(
        db,
        r9,
        rep,
        "Insight Public Sector",
        Decimal("15125.50"),
        date.today() - timedelta(days=1),
        "Includes 3-year on-site warranty",
    )

    # Backdate so reports, ages and reminders look realistic.
    now = datetime.now(UTC)
    for r, days in [(r1, 40), (r2, 30), (r3, 6), (r4, 4), (r5, 3), (r6, 8), (r7, 5), (r9, 12)]:
        r.submitted_at = now - timedelta(days=days)
        if r.approved_at:
            r.approved_at = r.submitted_at + timedelta(days=min(3, days // 2))
        if r.ordered_at and r.approved_at:
            r.ordered_at = r.approved_at + timedelta(days=2)
        if r.received_at and r.ordered_at:
            r.received_at = r.ordered_at + timedelta(days=6)
        if r.closed_at and r.received_at:
            r.closed_at = r.received_at + timedelta(days=4)
        for st in r.current_steps:
            if st.state in (StepState.PENDING, StepState.UNASSIGNED):
                st.pending_since = now - timedelta(days=min(days, 4))

    # Closed history in the old PR Log layout (fictional rows), as the history import would load it.
    hdr = [
        "PR NO.",
        "PR DATE",
        "REQUESTOR (LAST NAME, FIRST NAME)",
        "PR TOTAL",
        "PO NO.",
        "FINAL ORDER AMOUNT",
        "DIFFERENCE",
        "VENDOR",
        "BUSINESS SIZE CLASSIFICATION (LB/SB/SDB/WOSB/HZ/VO/SDVO)",
        "DESCRIPTION",
        "PROGRAM NAME",
        "PROJECT NO.",
        "ACCOUNT NO.",
        "ORDER RECEIVED DATE(S)",
        "STATUS/NOTES",
        "METHOD ORDERED BY",
        "CONFIRMATION NO.",
        "PROCESSED BY (PROCUREMENT REP LAST NAME)",
    ]
    rows = [
        [
            "D41-26",
            "3/12/26",
            "Requestor, Riley",
            "1840",
            "PO-26-0411",
            "1840",
            "0",
            "CDW Government",
            "LB",
            "Docking stations (8)",
            "",
            "",
            "7050-500-100",
            "3/30/26",
            "Delivered to SHV.",
            "PO Form",
            "CDW-88812",
            "Finance",
        ],
        [
            "D52-26",
            "4/20/26",
            "Lee, Jordan",
            "12600",
            "PO-26-0517",
            "13150",
            "550",
            "Keysight",
            "LB",
            "Oscilloscope",
            "SDA",
            "240010.00.1001.AB.00",
            "5000-400-100",
            "5/28/26",
            "Price increase accepted by PM.",
            "PO Form",
            "",
            "Finance",
        ],
        [
            "D63-26",
            "5/30/26",
            "Patel, Sam",
            "325",
            "",
            "325",
            "0",
            "Bossier Office Supply",
            "WOSB",
            "Training room chairs",
            "",
            "",
            "8050-300-300",
            "6/4/26",
            "",
            "P-Card",
            "",
            "Finance",
        ],
    ]
    buf = io.StringIO()
    csv.writer(buf).writerows([hdr, *rows])
    hi.apply_pr_log(db, read_table("demo-prlog.csv", buf.getvalue().encode()), users["finance"], "demo-prlog.csv")
    db.commit()
    return [
        "created 9 demo requests (draft through closed, one with an RFQ out), 4 line photos and 3 imported history rows"
    ]
