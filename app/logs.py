"""The Procurement logs as one Excel workbook (HR procedure steps 6, 9, 12, 15 and 18-19).

The tracker is the system of record; this export is for anyone who still works from the logs.
- One PR Log sheet per fiscal year (FY27, FY26, ...), with exactly the column headings of the
  existing PR Log, so the file can be read back by the PR Log importer.
- RFQ Log, PO Log and Receiving sheets. Their columns are provisional until the sample RFQ and PO
  logs (attachments 6 and 9) are provided.
- Vendor register: each vendor's SAM.gov status and latest check (procedure step 8).
"""

from __future__ import annotations

import io
import re
from datetime import date, datetime
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import PurchaseRequest, Receipt, Vendor, VendorCheck, full_loading
from app.workflow import local_date

PR_LOG_HEADERS = [
    "PR NO.",
    "PR DATE",
    "REQUESTOR (LAST NAME, FIRST NAME)",
    "PR TOTAL",
    "PO NO.",
    "FINAL ORDER AMOUNT",
    "DIFFERENCE (BETWEEN PR AND FINAL ORDER AMOUNT)",
    "VENDOR",
    "BUSINESS SIZE CLASSIFICATION (LB/SB/SDB/WOSB/HZ/\nVO/SDVO)",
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
PR_LOG_WIDTHS = [10, 12, 22, 14, 12, 14, 16, 28, 16, 34, 16, 24, 14, 16, 34, 14, 20, 16]
RFQ_HEADERS = [
    "RFQ NO.",
    "RFQ SENT",
    "QUOTES DUE",
    "PR NO.",
    "DESCRIPTION",
    "QUOTES RECEIVED",
    "SELECTED VENDOR",
    "SELECTED AMOUNT",
    "TECHNICAL LEAD (CONFIRMED SELECTION)",
    "CONFIRMED ON",
    "PROCESSED BY",
]
PO_HEADERS = [
    "PO NO.",
    "PO SENT",
    "PR NO.",
    "VENDOR",
    "BUSINESS SIZE",
    "PO AMOUNT",
    "PROJECT NO.",
    "ACCOUNT NO.",
    "REVIEWED BY (PROCUREMENT MGMT)",
    "REVIEWED ON",
    "FULLY EXECUTED",
    "PROCESSED BY",
]
RECEIVING_HEADERS = [
    "PR NO.",
    "LINE",
    "DESCRIPTION",
    "QTY",
    "RECEIVED ON",
    "CONFIRMED BY",
    "PROJECT NO.",
    "ACCOUNT NO.",
    "NOTE",
]

HEADER_FILL = PatternFill("solid", fgColor="D9E1F2")
MONEY_FORMAT = '_("$"* #,##0.00_);_("$"* \\(#,##0.00\\);_("$"* "-"??_);_(@_)'


def _safe(v: object) -> object:
    """Numbers and dates stay typed; text that Excel would run as a formula is neutralised."""
    if v is None:
        return ""
    if isinstance(v, (Decimal, int, float, date, datetime)):
        return float(v) if isinstance(v, Decimal) else v
    s = str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def _last_first(name: str) -> str:
    parts = name.split()
    return f"{parts[-1]}, {' '.join(parts[:-1])}" if len(parts) > 1 else name


def _last(name: str) -> str:
    return name.split()[-1] if name.split() else ""


def _sheet(
    wb: Workbook,
    title: str,
    heading: str,
    headers: list[str],
    rows: list[list[object]],
    widths: list[int] | None = None,
    money_cols: tuple[int, ...] = (),
    date_cols: tuple[int, ...] = (),
) -> None:
    ws = wb.create_sheet(title)
    ws.append([heading])
    ws["A1"].font = Font(bold=True, size=12)
    ws.append(headers)
    for c in ws[2]:
        c.font, c.fill = Font(bold=True), HEADER_FILL
        c.alignment = Alignment(wrap_text=True, vertical="top")
    for r in rows:
        ws.append([_safe(v) for v in r])
    for i, w in enumerate(widths or [16] * len(headers), start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    for row in ws.iter_rows(min_row=3):
        for i in money_cols:
            row[i].number_format = MONEY_FORMAT
        for i in date_cols:
            row[i].number_format = "mm-dd-yy"
    ws.freeze_panes = "B3"


def _d(v: datetime | date | None) -> date | None:
    return local_date(v) if isinstance(v, datetime) else v


def build_workbook(db: Session) -> bytes:
    reqs = db.scalars(
        select(PurchaseRequest)
        .where(PurchaseRequest.pr_number.is_not(None))
        .order_by(PurchaseRequest.pr_number)
        .options(*full_loading())
    ).all()
    wb = Workbook()
    wb.remove(wb.active)

    by_fy: dict[str, list[PurchaseRequest]] = {}
    for r in reqs:
        m = re.match(r"\d+-(\d{2})$", r.pr_number or "")
        by_fy.setdefault(m[1] if m else "Other", []).append(r)
    for fy in sorted(by_fy, reverse=True):
        rows = []
        for r in by_fy[fy]:
            latest = r.notes[-1].body if r.notes else ""
            received = "; ".join(sorted({x.received_on.strftime("%m/%d/%y") for x in r.receipts})) or r.received_dates
            rows.append(
                [
                    r.pr_number,
                    _d(r.submitted_at),
                    _last_first(r.requestor.display_name),
                    r.total,
                    r.po_number or "",
                    r.final_order_amount,
                    r.order_difference,
                    r.vendor or (r.vendor_record.name if r.vendor_record else ""),
                    r.business_size or (r.vendor_record.business_size if r.vendor_record else ""),
                    r.title,
                    r.project.program_name if r.project else "",
                    r.project.number if r.project else "",
                    r.account.number if r.account else "",
                    received,
                    f"{r.status_label}{': ' + latest if latest else ''}",
                    r.order_method,
                    r.confirmation_number,
                    _last(r.buyer.display_name) if r.buyer else "",
                ]
            )
        title = f"FY{fy}" if fy != "Other" else "Other"
        _sheet(
            wb,
            title,
            f"PROCUREMENT REQUEST (PR) NUMBER LOG FOR {title}",
            PR_LOG_HEADERS,
            rows,
            PR_LOG_WIDTHS,
            money_cols=(3, 5, 6),
            date_cols=(1,),
        )

    rfqs = [r for r in reqs if r.rfq_number]
    _sheet(
        wb,
        "RFQ Log",
        "REQUEST FOR QUOTATION (RFQ) LOG",
        RFQ_HEADERS,
        [
            [
                r.rfq_number,
                r.rfq_issued_on,
                r.rfq_due_on,
                r.pr_number,
                r.title,
                len(r.quotes),
                next((q.vendor_name for q in r.quotes if q.selected), ""),
                next((q.amount for q in r.quotes if q.selected), None),
                r.selection_confirmed_by,
                r.selection_confirmed_on,
                _last(r.buyer.display_name) if r.buyer else "",
            ]
            for r in sorted(rfqs, key=lambda r: r.rfq_number)
        ],
        [12, 12, 12, 10, 34, 10, 26, 14, 22, 12, 14],
        money_cols=(7,),
        date_cols=(1, 2, 9),
    )

    pos = [r for r in reqs if re.match(r"^\d{4}-\d{3}$", r.po_number or "")]
    _sheet(
        wb,
        "PO Log",
        "PURCHASE ORDER (PO) LOG",
        PO_HEADERS,
        [
            [
                r.po_number,
                r.po_sent_on,
                r.pr_number,
                r.vendor or (r.vendor_record.name if r.vendor_record else ""),
                r.business_size or (r.vendor_record.business_size if r.vendor_record else ""),
                r.final_order_amount if r.final_order_amount is not None else r.total,
                r.project.number if r.project else "",
                r.account.number if r.account else "",
                r.po_reviewed_by.display_name if r.po_reviewed_by else "",
                _d(r.po_reviewed_at),
                r.po_executed_on,
                _last(r.buyer.display_name) if r.buyer else "",
            ]
            for r in sorted(pos, key=lambda r: r.po_number)
        ],
        [12, 12, 10, 28, 12, 14, 24, 14, 24, 12, 12, 14],
        money_cols=(5,),
        date_cols=(1, 9, 10),
    )

    receipts = db.scalars(
        select(Receipt)
        .join(PurchaseRequest)
        .where(PurchaseRequest.pr_number.is_not(None))
        .order_by(Receipt.received_on.desc(), Receipt.id.desc())
    ).all()
    _sheet(
        wb,
        "Receiving",
        "RECEIVING REPORT LIST",
        RECEIVING_HEADERS,
        [
            [
                x.request.pr_number,
                x.line.position if x.line else "",
                x.line.description if x.line else "",
                x.quantity,
                x.received_on,
                x.recorded_by.display_name if x.recorded_by else "",
                x.request.project.number if x.request.project else "",
                x.request.account.number if x.request.account else "",
                x.note,
            ]
            for x in receipts
        ],
        [10, 6, 34, 8, 12, 20, 24, 14, 30],
        date_cols=(4,),
    )

    _vendor_register(db, wb)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


VENDOR_HEADERS = [
    "VENDOR", "UEI", "CAGE", "ACTIVE", "BUSINESS SIZE", "SAM.GOV RESULT", "REASONS",
    "LAST CHECKED", "REGISTRATION EXPIRES", "MARKED EXCLUDED", "CHECKS ON FILE",
]  # fmt: skip


def _vendor_register(db: Session, wb: Workbook) -> None:
    counts = dict(db.execute(select(VendorCheck.vendor_id, func.count()).group_by(VendorCheck.vendor_id)).all())
    vendors = db.scalars(select(Vendor).order_by(Vendor.is_active.desc(), Vendor.name)).all()
    rows = [
        [
            v.name, v.uei, v.cage, "Yes" if v.is_active else "No", v.business_size, v.sam_result,
            "; ".join(v.sam_reasons.splitlines()), v.sam_checked_on, v.sam_expires_on,
            "Yes" if v.sam_excluded else "No", counts.get(v.id, 0),
        ]
        for v in vendors
    ]  # fmt: skip
    _sheet(
        wb, "Vendor register", "VENDOR REGISTER (SAM.GOV)", VENDOR_HEADERS, rows,
        [30, 14, 8, 8, 24, 12, 50, 12, 12, 10, 10], date_cols=(7, 8),
    )  # fmt: skip
