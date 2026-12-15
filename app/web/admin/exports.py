"""Admin PR Log export, reports and the per-request audit file."""

from __future__ import annotations

import csv
import io

from fastapi import Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import workflow as wf
from app.auth import admin_user
from app.db import get_db
from app.models import (
    InvoiceStatus,
    PurchaseRequest,
    User,
    full_loading,
)
from app.web.admin.shared import (
    load_request,
    router,
)
from app.web.common import (
    opt_int,
    render,
)

# --------------------------------------------------------------------------- PR Log export


PR_LOG_COLUMNS = [
    "PR NO.",
    "PR DATE",
    "REQUESTOR (LAST NAME, FIRST NAME)",
    "PR TOTAL",
    "PO NO.",
    "FINAL ORDER AMOUNT",
    "DIFFERENCE (BETWEEN PR AND FINAL ORDER AMOUNT)",
    "VENDOR",
    "BUSINESS SIZE CLASSIFICATION",
    "DESCRIPTION",
    "PROGRAM NAME",
    "PROJECT NO.",
    "ACCOUNT NO.",
    "ORDER RECEIVED DATE(S)",
    "STATUS",
    "LATEST NOTE",
    "METHOD ORDERED BY",
    "CONFIRMATION NO.",
    "PROCESSED BY",
    "COST TYPE",
    "APPROVALS",
    "NEED BY",
    "CATEGORY",
    "COMPETITION",
    "VENDOR UEI",
    "PAYMENT METHOD",
    "INVOICED",
    "PAID",
    "ON BEHALF OF",
]


def _csv_safe(v: object) -> str:
    # Stop spreadsheet formula injection: Excel runs cells starting with = + - @.
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


@router.get("/export/procurement-logs.xlsx")
def export_logs(user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    """PR Log (one sheet per fiscal year, same headings as the old log), RFQ Log, PO Log, Receiving."""
    from app.logs import build_workbook

    data = build_workbook(db)
    name = f"Procurement-logs-{wf.now():%Y%m%dT%H%MZ}.xlsx"
    return StreamingResponse(
        iter([data]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.get("/export/pr-log.csv")
def export(user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    rows = db.scalars(
        select(PurchaseRequest)
        .where(PurchaseRequest.pr_number.is_not(None))
        .order_by(PurchaseRequest.id)
        .options(*full_loading())
    ).all()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(PR_LOG_COLUMNS)
    for r in rows:
        diff = r.order_difference
        approvals = "; ".join(
            f"{s.label}: {s.decided_by.display_name if s.decided_by else s.assignee_label} ({s.state.value})"
            for s in r.current_steps
        )
        w.writerow(
            [
                _csv_safe(x)
                for x in [
                    r.pr_number,
                    wf.local_date(r.submitted_at).isoformat() if r.submitted_at else "",
                    r.requestor.display_name,
                    r.total,
                    r.po_number,
                    r.final_order_amount if r.final_order_amount is not None else "",
                    diff if diff is not None else "",
                    r.vendor,
                    r.business_size,
                    r.title,
                    r.project.program_name if r.project else "",
                    r.project.number if r.project else "",
                    r.account.number if r.account else "",
                    "; ".join(sorted({str(x.received_on) for x in r.receipts})) or r.received_dates,
                    r.status_label,
                    r.notes[-1].body if r.notes else "",
                    r.order_method,
                    r.confirmation_number,
                    r.buyer.display_name if r.buyer else "",
                    r.cost_type.value,
                    approvals,
                    r.need_by_date.isoformat() if r.need_by_date else "",
                    r.category.name if r.category else "",
                    r.competition_type.value if r.competition_type else "",
                    r.vendor_record.uei if r.vendor_record else "",
                    r.payment_method.value if r.payment_method else "",
                    r.invoiced_total if r.invoices else "",
                    "yes" if r.invoices and all(i.status == InvoiceStatus.PAID for i in r.invoices) else "",
                    r.submitted_by.display_name if r.submitted_by else "",
                ]
            ]
        )
    wf.audit(db, None, user, "exported", f"PR Log exported ({len(rows)} rows)")
    db.commit()
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="pr-log-{wf.now():%Y%m%d}.csv"'},
    )


# --------------------------------------------------------------------------- reports


@router.get("/reports")
def reports(request: Request, fy: str = "", user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    from app import reports as rpt

    years = rpt.fiscal_years(db)
    year = opt_int(fy) if opt_int(fy) and 1900 <= opt_int(fy) <= 2200 else (years[0] if years else None)
    return render(request, "admin/reports.html", user=user, years=years, year=year, r=rpt.build(db, year))


# --------------------------------------------------------------------------- audit file


@router.get("/requests/{req_id}/audit.zip")
def audit_zip(req_id: int, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    from app import auditfile

    req = load_request(db, req_id)
    data = auditfile.build_zip(req)
    wf.audit(db, req, user, "audit_file_exported", "Audit file (ZIP) downloaded", size=len(data))
    db.commit()
    name = f"{req.ref.replace(' ', '-').replace('#', '')}-audit-{wf.now():%Y%m%dT%H%MZ}.zip"
    return StreamingResponse(
        iter([data]), media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{name}"'}
    )
