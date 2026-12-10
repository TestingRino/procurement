"""Numbers for the admin Reports page. Plain Python over a fiscal year's requests: the volume
(hundreds of PRs a year) doesn't need database-side aggregation."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import UTC, date, datetime
from decimal import Decimal
from statistics import median
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ApprovalStep, PurchaseRequest, RequestStatus, StepState, list_loading
from app.workflow import fiscal_year, get_app_settings

COMMITTED = {RequestStatus.APPROVED, RequestStatus.ORDERED, RequestStatus.RECEIVED, RequestStatus.CLOSED}
ORDERED_PLUS = {RequestStatus.ORDERED, RequestStatus.RECEIVED, RequestStatus.CLOSED}
SMALL = {"SB", "SDB", "WOSB", "HZ", "VO", "SDVO"}


def _utc(d: datetime | None) -> datetime | None:
    if d is not None and d.tzinfo is None:
        return d.replace(tzinfo=UTC)
    return d


def fiscal_years(db: Session) -> list[int]:
    start = get_app_settings(db).fiscal_year_start_month
    dates = db.scalars(select(PurchaseRequest.submitted_at).where(PurchaseRequest.submitted_at.is_not(None))).all()
    return sorted({fiscal_year(d, start) for d in dates}, reverse=True)


def _days(a: datetime | None, b: datetime | None) -> float | None:
    a, b = _utc(a), _utc(b)
    if a is None or b is None:
        return None
    return (b - a).total_seconds() / 86400


def _ranked(totals: dict[str, Decimal]) -> list[dict[str, Any]]:
    top = max(totals.values(), default=Decimal("0")) or Decimal("1")
    return [
        {"label": k, "amount": v, "of_max": float(v / top)} for k, v in sorted(totals.items(), key=lambda kv: -kv[1])
    ]


def build(db: Session, year: int | None) -> dict[str, Any]:
    start_month = get_app_settings(db).fiscal_year_start_month
    reqs = [
        r
        for r in db.scalars(
            select(PurchaseRequest).where(PurchaseRequest.submitted_at.is_not(None)).options(*list_loading())
        ).all()
        if year is None or fiscal_year(r.submitted_at, start_month) == year
    ]
    effective = [r.resume_status or r.status for r in reqs]
    committed = [r for r, st in zip(reqs, effective, strict=True) if st in COMMITTED]
    ordered = [r for r, st in zip(reqs, effective, strict=True) if st in ORDERED_PLUS]

    by_project: dict[str, Decimal] = defaultdict(Decimal)
    by_account: dict[str, Decimal] = defaultdict(Decimal)
    by_type: dict[str, Decimal] = defaultdict(Decimal)
    by_category: dict[str, Decimal] = defaultdict(Decimal)
    for r in committed:
        amt = r.approval_amount
        by_type[r.cost_type.value.title()] += amt
        by_project[r.project.label if r.project else "(Indirect – no project)"] += amt
        by_account[r.account.label if r.account else "(none)"] += amt
        by_category[r.category.name if r.category else "(none)"] += amt

    by_size: dict[str, Decimal] = defaultdict(Decimal)
    for r in ordered:
        by_size[r.business_size or "Unknown"] += r.final_order_amount if r.final_order_amount is not None else r.total
    total_ordered = sum(by_size.values(), Decimal("0"))
    # A vendor can carry several codes ("SB; WOSB"): it counts as small if any code is a small one.
    small_total = sum((v for k, v in by_size.items() if set(re.split(r"[;,/\s]+", k)) & set(SMALL)), Decimal("0"))

    stages = {
        "Submitted → approved": [_days(r.submitted_at, r.approved_at) for r in reqs],
        "Approved → ordered": [_days(r.approved_at, r.ordered_at) for r in reqs],
        "Ordered → received": [_days(r.ordered_at, r.received_at) for r in reqs],
        "Received → closed": [_days(r.received_at, r.closed_at) for r in reqs],
    }
    cycle = []
    for label, vals in stages.items():
        v = [x for x in vals if x is not None]
        cycle.append(
            {
                "label": label,
                "n": len(v),
                "median": round(median(v), 1) if v else None,
                "max": round(max(v), 1) if v else None,
            }
        )

    waiting = db.scalars(
        select(ApprovalStep)
        .join(PurchaseRequest)
        .where(
            PurchaseRequest.status == RequestStatus.IN_APPROVAL,
            ApprovalStep.round == PurchaseRequest.approval_round,
            ApprovalStep.state.in_([StepState.PENDING, StepState.UNASSIGNED]),
            ApprovalStep.pending_since.is_not(None),
        )
        .order_by(ApprovalStep.pending_since)
        .limit(10)
    ).all()
    now = datetime.now(UTC)
    late = [
        r
        for r in reqs
        if r.need_by_date
        and r.need_by_date < date.today()
        and (r.resume_status or r.status) in {RequestStatus.IN_APPROVAL, RequestStatus.APPROVED, RequestStatus.ORDERED}
    ]

    counts: dict[str, int] = defaultdict(int)
    for r in reqs:
        counts[r.status_label] += 1
    return {
        "count": len(reqs),
        "committed_total": sum((r.approval_amount for r in committed), Decimal("0")),
        "counts": dict(counts),
        "by_type": _ranked(by_type),
        "by_project": _ranked(by_project),
        "by_account": _ranked(by_account),
        "by_category": _ranked(by_category),
        "by_size": _ranked(by_size),
        "ordered_total": total_ordered,
        "small_total": small_total,
        "small_pct": float(small_total / total_ordered * 100) if total_ordered else None,
        "cycle": cycle,
        "waiting": [{"step": s, "days": round(_days(s.pending_since, now) or 0, 1)} for s in waiting],
        "late": late,
    }
