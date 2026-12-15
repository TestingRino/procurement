"""Template rendering, flash messages and form parsing shared by the web routes."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from app.fmt import qty
from app.models import (
    COMPETITION_LABELS,
    STATUS_LABELS,
    Account,
    CompetitionType,
    CostType,
    LineItem,
    Location,
    Project,
    PurchaseCategory,
    PurchaseRequest,
    RequestStatus,
    User,
)
from app.security import CSRF_FIELD, CSRF_HEADER, csrf_token

templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))


def money(v: Decimal | None) -> str:
    return "" if v is None else f"${v:,.2f}"


def initials(name: object) -> str:
    """ "Bailey Buyer" -> "BB", for the PR Tracker's Rep column."""
    return "".join(w[0] for w in str(name).split() if w[:1].isalpha()).upper()


def utc(v: datetime | None) -> str:
    return "" if v is None else v.strftime("%Y-%m-%d %H:%M UTC")


# Empty fields on a new (unsaved) request are None; show them as blank, never the word "None".
templates.env.finalize = lambda v: "" if v is None else v
templates.env.filters["money"] = money
templates.env.filters["qty"] = qty
templates.env.filters["utc"] = utc
templates.env.filters["initials"] = initials
templates.env.globals["STATUS_LABELS"] = STATUS_LABELS
templates.env.globals["COMPETITION_LABELS"] = COMPETITION_LABELS
templates.env.globals["CSRF_FIELD"] = CSRF_FIELD
templates.env.globals["CSRF_HEADER"] = CSRF_HEADER


def flash(request: Request, message: str, kind: str = "info") -> None:
    # Reassign (don't append in place): the session only saves when a key is set.
    request.session["flash"] = [*request.session.get("flash", []), {"kind": kind, "message": message}]


def render(request: Request, template: str, status_code: int = 200, **ctx: Any) -> HTMLResponse:
    messages = request.session.pop("flash", [])
    return templates.TemplateResponse(
        request,
        template,
        {
            "csrf_token": csrf_token(request),
            "messages": messages,
            "request_id": getattr(request.state, "request_id", ""),
            **ctx,
        },
        status_code=status_code,
    )


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


# Database column limits: money is NUMERIC(14,2), quantities NUMERIC(12,2). Anything bigger would be a
# database error (HTTP 500) on PostgreSQL, so it is refused with a message instead.
MAX_MONEY = Decimal("999999999999.99")
MAX_QTY = Decimal("9999999999.99")
MAX_INT = 2_147_483_647
MAX_TEXT = 10_000  # longest free-text field accepted (instructions, justification, notes)


def _number(raw: object, field: str, errors: list[str], limit: Decimal) -> Decimal | None:
    s = str(raw or "").replace("$", "").replace(",", "").strip()
    if not s:
        return None
    try:
        d = Decimal(s)
        if not d.is_finite():
            raise InvalidOperation
        d = d.quantize(Decimal("0.01"))
    except InvalidOperation:
        errors.append(f"{field}: '{str(raw)[:30]}' is not a number.")
        return None
    if abs(d) > limit:
        errors.append(f"{field}: {str(raw)[:30]} is too large (the most allowed is {limit:,}).")
        return None
    return d


def parse_money(
    raw: object, field: str, errors: list[str], allow_blank: bool = True, limit: Decimal = MAX_MONEY
) -> Decimal | None:
    d = _number(raw, field, errors, limit)
    if d is None:
        if not str(raw or "").strip() and not allow_blank:
            errors.append(f"{field} is required.")
        return None
    if d < 0:
        errors.append(f"{field} cannot be negative.")
    return d


def parse_date(raw: object, field: str, errors: list[str]) -> date | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        errors.append(f"{field}: '{s}' is not a date (use YYYY-MM-DD).")
        return None


def parse_qty(raw: object, field: str, errors: list[str]) -> Decimal | None:
    """Like parse_money but allows negatives (returns, credit memos)."""
    return _number(raw, field, errors, MAX_QTY)


def opt_int(raw: object) -> int | None:
    """A whole number from a form (an id or a count). Anything that wouldn't fit the database is None."""
    s = str(raw or "").strip()
    # ASCII digits only: str.isdigit() also accepts characters such as "²" that int() rejects.
    return int(s) if s.isascii() and s.isdecimal() and len(s) <= 10 and int(s) <= MAX_INT else None


PAGE_SIZE = 50


def make_pager(total: int, page: int | None, params: dict[str, str], size: int = PAGE_SIZE) -> dict[str, Any]:
    """Paging for a list. `params` are the active filters, kept in the previous/next links."""
    from urllib.parse import urlencode

    pages = max(1, -(-total // size))
    page = min(max(page or 1, 1), pages)
    return {
        "page": page,
        "pages": pages,
        "total": total,
        "size": size,
        "offset": (page - 1) * size,
        "first": (page - 1) * size + 1 if total else 0,
        "last": min(page * size, total),
        "qs": urlencode({k: v for k, v in params.items() if v}),
    }


def too_long(value: str, field: str, errors: list[str], limit: int = MAX_TEXT) -> str:
    if len(value) > limit:
        errors.append(f"{field} is too long ({len(value):,} characters; the most allowed is {limit:,}).")
    return value


def reference_choices(db: Session) -> dict[str, Any]:
    return {
        "projects": db.scalars(select(Project).where(Project.is_active.is_(True)).order_by(Project.name)).all(),
        "direct_accounts": db.scalars(
            select(Account)
            .where(Account.is_active.is_(True), Account.cost_type == CostType.DIRECT)
            .order_by(Account.name)
        ).all(),
        "indirect_accounts": db.scalars(
            select(Account)
            .where(Account.is_active.is_(True), Account.cost_type == CostType.INDIRECT)
            .order_by(Account.name)
        ).all(),
        "locations": db.scalars(select(Location).where(Location.is_active.is_(True)).order_by(Location.name)).all(),
        "categories": db.scalars(
            select(PurchaseCategory).where(PurchaseCategory.is_active.is_(True)).order_by(PurchaseCategory.name)
        ).all(),
        "people": db.scalars(select(User).where(User.is_active.is_(True)).order_by(User.display_name)).all(),
        "competition_types": list(CompetitionType),
    }


def apply_request_form(db: Session, req: PurchaseRequest, form: FormData) -> list[str]:
    """Copy the requestor-editable fields (header + line items) from a form. Returns errors."""
    errors: list[str] = []
    req.title = " ".join(str(form.get("title", "")).split())[:200]  # one line, no stray whitespace
    if not req.title:
        errors.append("Give the request a short title.")
    try:
        req.cost_type = CostType(str(form.get("cost_type", "")))
    except ValueError:
        errors.append("Choose Direct or Indirect.")
        req.cost_type = CostType.INDIRECT
    if req.cost_type == CostType.DIRECT:
        pid = opt_int(form.get("project_id"))
        req.project = db.get(Project, pid) if pid else None
        aid = opt_int(form.get("direct_account_id"))
    else:
        req.project = None
        aid = opt_int(form.get("indirect_account_id"))
    acct = db.get(Account, aid) if aid else None
    req.account = acct if acct is not None and acct.cost_type == req.cost_type else None
    lid = opt_int(form.get("location_id"))
    req.location = db.get(Location, lid) if lid else None
    req.is_services = form.get("is_services") == "on"
    req.deliver_to_poc = str(form.get("deliver_to_poc", "")).strip()[:200]
    req.technical_poc = str(form.get("technical_poc", "")).strip()[:200]
    req.special_instructions = too_long(
        str(form.get("special_instructions", "")).strip(), "Special instructions", errors
    )
    req.need_by_date = parse_date(form.get("need_by_date"), "Need-by date", errors)
    req.pop_start = (
        parse_date(form.get("pop_start"), "Period of performance start", errors) if req.is_services else None
    )
    req.pop_end = parse_date(form.get("pop_end"), "Period of performance end", errors) if req.is_services else None
    cid = opt_int(form.get("category_id"))
    req.category = db.get(PurchaseCategory, cid) if cid else None
    try:
        req.competition_type = (
            CompetitionType(str(form.get("competition_type", ""))) if form.get("competition_type") else None
        )
    except ValueError:
        req.competition_type = None
    quotes = opt_int(form.get("quotes_received"))
    if quotes is not None and quotes > 1000:
        errors.append("Number of quotes received: enter a number up to 1,000.")
        quotes = None
    req.quotes_received = quotes
    req.sole_source_justification = too_long(
        str(form.get("sole_source_justification", "")).strip(), "The sole-source justification", errors
    )
    req.shipping = parse_money(form.get("shipping"), "Shipping", errors) or Decimal("0")
    req.sales_tax = parse_money(form.get("sales_tax"), "Sales tax", errors) or Decimal("0")

    fields = ["id", "description", "part_number", "vendor", "quantity", "unit_of_measure", "unit_price", "url", "notes"]
    cols = {f: form.getlist(f"line_{f}") for f in fields}
    n = max((len(v) for v in cols.values()), default=0)
    existing = {li.id: li for li in req.lines if li.id is not None}
    new_lines: list[LineItem] = []
    for i in range(n):
        row = {f: str(cols[f][i]).strip() if i < len(cols[f]) else "" for f in fields}
        if not any(v for k, v in row.items() if k not in ("id", "quantity", "unit_of_measure")):
            continue  # blank row (quantity and unit default to 1 / EA, so they don't count)
        pos = len(new_lines) + 1
        if not row["description"]:
            errors.append(f"Line {pos}: description is required.")
        qty = parse_money(row["quantity"], f"Line {pos} quantity", errors, allow_blank=False, limit=MAX_QTY)
        price = parse_money(row["unit_price"], f"Line {pos} unit price", errors, allow_blank=False)
        too_long(row["description"], f"Line {pos} description", errors)
        too_long(row["notes"], f"Line {pos} notes", errors)
        url = row["url"]
        if url and not url.lower().startswith(("https://", "http://")):
            errors.append(f"Line {pos}: link must start with https://")
        # Keep each existing line (matched by its hidden id) so its photos and receipts stay attached.
        li = existing.pop(opt_int(row["id"]) or 0, None)
        li = li or LineItem()
        li.position, li.description = pos, row["description"]
        li.part_number, li.vendor = row["part_number"][:200], row["vendor"][:200]
        li.quantity, li.unit_price = qty or Decimal("0"), price or Decimal("0")
        li.unit_of_measure = (row["unit_of_measure"] or "EA").upper()[:20]
        li.url, li.notes = url[:2000], row["notes"]
        new_lines.append(li)
    for gone in existing.values():
        if gone.receipts:
            new_lines.append(gone)  # kept so the error page and rollback stay consistent
            errors.append(
                f"Line {gone.position} ({gone.description[:40]}) has recorded receipts, so it can't be "
                "removed. Change its quantity instead."
            )
    # Removed lines are deleted; their photos stay on the request as whole-request files.
    req.lines[:] = new_lines
    if not errors and req.total > MAX_MONEY:
        errors.append(
            f"The request total is too large (the most allowed is ${MAX_MONEY:,}). "
            "Check the quantities and unit prices."
        )
    return errors


def editable_statuses() -> set[RequestStatus]:
    return {RequestStatus.DRAFT, RequestStatus.RETURNED}


def apply_requested_for(db: Session, req: PurchaseRequest, form: FormData, user: User) -> list[str]:
    """'Requesting for someone else': the named person becomes the requestor; the person typing is
    recorded as submitted_by. Both are kept out of the approval chain."""
    rid = opt_int(form.get("requested_for_id"))
    if not rid or rid == user.id:
        req.requestor_id, req.submitted_by_id = user.id, None
        req.requestor = user
        return []
    other = db.get(User, rid)
    if other is None or not other.is_active:
        return ["The person you are requesting for is not an active user."]
    req.requestor = other
    req.submitted_by = user
    return []
