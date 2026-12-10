"""Bring existing work into the tracker.

1. PR Log history (PRLog.xlsx or its CSV): one purchase request per row, with its PR number,
   date, requestor, totals, PO, vendor, project/account, received date, notes and buyer.
   Approvals for these PRs happened outside the tracker, so imported requests carry no
   approval steps; the original row is kept in the audit history instead.
2. A filled-in Excel PR Request Form (the old template): becomes a draft request for the
   person uploading it, who then completes the new fields and submits it normally.

Matching rules (shown in the preview before anything is saved):
- PR numbers already in the tracker are skipped, so re-importing the same log is safe.
- Requestors are matched to users by name ("Last, First" or "First Last"). Unknown people get
  an inactive placeholder user; an admin can set their real email later on the Users page.
- Projects and accounts are matched by number. Unknown ones are created INACTIVE (kept for
  history, hidden from new requests until an admin activates them).
- Vendors are matched by name; unknown ones are added to the vendor list with the logged
  business size and no SAM.gov check (so they must be checked before any new order).
- Rows with a received date become Closed (or Received, if "close completed orders" is off);
  rows with a PO or final amount become Ordered; others become Approved.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.importer import Change, ImportFileError, ImportPlan, _norm, read_table
from app.models import (
    Account,
    BusinessSize,
    CostType,
    LineItem,
    Location,
    Note,
    NumberCounter,
    PrCounter,
    Project,
    PurchaseRequest,
    Receipt,
    RequestStatus,
    User,
    Vendor,
)
from app.workflow import audit

PLACEHOLDER_DOMAIN = "imported.invalid"

PRLOG_COLUMNS: dict[str, list[str]] = {
    "pr_number": ["prno", "prnumber", "pr"],
    "pr_date": ["prdate", "date", "requestdate"],
    "requestor": ["requestorlastnamefirstname", "requestor", "requestedby"],
    "pr_total": ["prtotal", "total"],
    "po_number": ["pono", "ponumber", "po"],
    "final_amount": ["finalorderamount", "orderamount"],
    "vendor": ["vendor", "vendorsubcontractor"],
    "business_size": ["businesssize"],  # prefix match: the real header lists the codes
    "description": ["description", "itemdescription", "title"],
    "program": ["programname", "program"],
    "project": ["projectno", "projectnumber", "project"],
    "account": ["accountno", "accountnumber", "account"],
    "received": ["orderreceiveddates", "orderreceiveddate", "receiveddates", "received"],
    "notes": ["statusnotes", "notes", "status"],
    "method": ["methodorderedby", "method"],
    "confirmation": ["confirmationno", "confirmationnumber"],
    "processed_by": ["processedbyprocurementreplastname", "processedby", "buyer"],
    "program_ref": ["programprreferenceno", "programprreference"],
    "sheet": ["sheet"],
}
# Header names used when several yearly sheets (FY23, FY24, ...) are combined into one table.
CANONICAL_HEADERS = {
    "pr_number": "PR NO.",
    "pr_date": "PR DATE",
    "requestor": "REQUESTOR (LAST NAME, FIRST NAME)",
    "pr_total": "PR TOTAL",
    "po_number": "PO NO.",
    "final_amount": "FINAL ORDER AMOUNT",
    "vendor": "VENDOR",
    "business_size": "BUSINESS SIZE CLASSIFICATION",
    "description": "DESCRIPTION",
    "program": "PROGRAM NAME",
    "project": "PROJECT NO.",
    "account": "ACCOUNT NO.",
    "received": "ORDER RECEIVED DATE(S)",
    "notes": "STATUS/NOTES",
    "method": "METHOD ORDERED BY",
    "confirmation": "CONFIRMATION NO.",
    "processed_by": "PROCESSED BY (PROCUREMENT REP LAST NAME)",
    "program_ref": "PROGRAM PR REFERENCE NO.",
    "sheet": "SHEET",
}
PO_NUMBER_RE = re.compile(r"^(\d{4})-(\d{3})$")
MAX_UNPACKED_BYTES = 150 * 1024 * 1024  # an .xlsx is a zip: refuse one that expands past this
MAX_FORM_PICTURES = 40
MAX_FORM_PICTURE_TOTAL_BYTES = 20 * 1024 * 1024


def check_workbook_size(data: bytes) -> None:
    """Refuse an oversize or zip-bomb workbook before it is parsed (REQ-002)."""
    import zipfile

    from app.config import get_settings

    limit = get_settings().upload_max_bytes
    if len(data) > limit:
        raise ImportFileError(f"This file is larger than the {limit // (1024 * 1024)} MB upload limit.")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            unpacked = sum(i.file_size for i in z.infolist())
    except zipfile.BadZipFile:
        return  # not a zip: the workbook loader reports it
    if unpacked > MAX_UNPACKED_BYTES:
        raise ImportFileError("This workbook expands to more data than the importer accepts.")


def read_pr_log(filename: str, data: bytes) -> list[list[str]]:
    """Read a PR Log. An .xlsx with one sheet per fiscal year (FY23, FY24, ...) is combined into one
    table; sheets without a PR Log header row are ignored. CSV files are read as they are."""
    if Path(filename).suffix.lower() != ".xlsx":
        return read_table(filename, data)
    from openpyxl import load_workbook

    from app.importer import _cell

    check_workbook_size(data)
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as e:  # openpyxl raises many types for corrupt files
        raise ImportFileError(f"Can't open the Excel file ({type(e).__name__}). Re-save it as .xlsx.") from e
    fields = list(CANONICAL_HEADERS)
    out: list[list[str]] = [[CANONICAL_HEADERS[f] for f in fields]]
    found_any = False
    for ws in wb.worksheets:
        rows = [[_cell(v) for v in r] for r in ws.iter_rows(values_only=True)]
        rows = [r for r in rows if any(c for c in r)]
        try:
            hdr, cols = _header(rows)
        except ImportFileError:
            continue  # not a PR Log sheet (e.g. instructions)
        found_any = True
        for r in rows[hdr + 1 :]:
            out.append(
                [ws.title if f == "sheet" else (r[cols[f]] if f in cols and cols[f] < len(r) else "") for f in fields]
            )
    wb.close()
    if not found_any:
        raise ImportFileError(
            "No sheet in this workbook has the PR Log headings ('PR NO.', 'PR TOTAL', 'DESCRIPTION')."
        )
    return out


PREFIX_FIELDS = {"business_size"}
ACCOUNT_RE = re.compile(r"\b(\d{4}-\d{3,4}-[\dX]{3})\b")


# --------------------------------------------------------------------------- small parsers


def parse_date(raw: str) -> date | None:
    raw = raw.strip()
    if not raw:
        return None
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", raw)
    if m:
        return date(int(m[1]), int(m[2]), int(m[3]))
    m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{2,4})$", raw)
    if m:
        y = int(m[3])
        return date(y + 2000 if y < 100 else y, int(m[1]), int(m[2]))
    return None


def parse_dates(raw: str) -> list[date]:
    out = []
    for part in re.split(r"[;,\n]| and ", raw):
        d = parse_date(part)
        if d:
            out.append(d)
    return out


def parse_amount(raw: str) -> Decimal | None:
    s = raw.replace("$", "").replace(",", "").strip()
    if not s:
        return None
    try:
        return Decimal(s).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def split_name(raw: str) -> tuple[str, str]:
    """'Myers, Brad' -> ('Brad', 'Myers'); 'Brad Myers' -> ('Brad', 'Myers')."""
    raw = " ".join(raw.split())
    if "," in raw:
        last, first = (p.strip() for p in raw.split(",", 1))
        return first, last
    parts = raw.split(" ")
    return (" ".join(parts[:-1]), parts[-1]) if len(parts) > 1 else ("", raw)


def name_keys(raw: str) -> set[str]:
    first, last = split_name(raw)
    return {_norm(f"{first} {last}"), _norm(f"{last} {first}")}


# --------------------------------------------------------------------------- PR Log


@dataclass
class _Ctx:
    users: dict[str, User]
    projects: dict[str, Project]
    accounts: dict[str, Account]
    vendors: dict[str, Vendor]
    admins_by_last: dict[str, list[User]]


def _context(db: Session) -> _Ctx:
    users: dict[str, User] = {}
    admins: dict[str, list[User]] = {}
    for u in db.scalars(select(User)).all():
        for k in name_keys(u.display_name):
            users.setdefault(k, u)
        if u.is_admin:
            admins.setdefault(_norm(split_name(u.display_name)[1]), []).append(u)
    return _Ctx(
        users=users,
        projects={p.number: p for p in db.scalars(select(Project)).all()},
        accounts={a.number: a for a in db.scalars(select(Account).order_by(Account.is_active.desc())).all()},
        vendors={_norm(v.name): v for v in db.scalars(select(Vendor)).all()},
        admins_by_last=admins,
    )


def _header(rows: list[list[str]]) -> tuple[int, dict[str, int]]:
    for i, row in enumerate(rows[:15]):
        normed = [_norm(c) for c in row]
        found: dict[str, int] = {}
        for fld, names in PRLOG_COLUMNS.items():
            for alias in names:
                idx = next(
                    (j for j, h in enumerate(normed) if (h.startswith(alias) if fld in PREFIX_FIELDS else h == alias)),
                    None,
                )
                if idx is not None:
                    found[fld] = idx
                    break
        if {"pr_number", "pr_total", "description"} <= found.keys():
            return i, found
    raise ImportFileError(
        "Couldn't find the PR Log header row. It needs at least 'PR NO.', 'PR TOTAL' and 'DESCRIPTION' columns "
        "in the first 15 rows (the headings of the existing PRLog.xlsx work as they are)."
    )


def plan_pr_log(db: Session, rows: list[list[str]], *, close_completed: bool = True) -> ImportPlan:
    hdr, cols = _header(rows)
    ctx = _context(db)
    existing = set(db.scalars(select(PurchaseRequest.pr_number).where(PurchaseRequest.pr_number.is_not(None))).all())
    seen: set[str] = set()
    changes: list[Change] = []

    def get(r: list[str], f: str) -> str:
        i = cols.get(f)
        return r[i].strip() if i is not None and i < len(r) else ""

    for n, r in enumerate(rows[hdr + 1 :], start=hdr + 2):
        pr, desc = get(r, "pr_number"), get(r, "description")
        if not pr and not desc:
            continue
        if not pr:
            changes.append(Change("skip", "", desc, ["No PR number."], n))
            continue
        if pr in existing:
            changes.append(Change("skip", pr, desc, ["Already in the tracker."], n))
            continue
        if pr in seen:
            changes.append(Change("skip", pr, desc, ["Duplicate PR number in the file; first row kept."], n))
            continue
        total = parse_amount(get(r, "pr_total"))
        if total is None:
            changes.append(Change("skip", pr, desc, ["PR TOTAL is missing or not a number."], n))
            continue
        seen.add(pr)
        details = []
        who = get(r, "requestor")
        if not who:
            details.append("No requestor: will be recorded as 'Unknown requestor'.")
        elif not (name_keys(who) & ctx.users.keys()):
            details.append(f"Requestor '{who}' isn't a user yet: an inactive placeholder will be created.")
        proj = get(r, "project")
        if proj and proj not in ctx.projects:
            details.append(f"Project {proj} not found: will be added as INACTIVE.")
        acct = get(r, "account")
        if acct and acct not in ctx.accounts:
            details.append(f"Account {acct} not found: will be added as INACTIVE.")
        vend = get(r, "vendor")
        if vend and _norm(vend) not in ctx.vendors:
            details.append(f"Vendor '{vend}' will be added to the vendor list (needs a SAM check before new orders).")
        status = _status_for(
            get(r, "received"), get(r, "po_number"), get(r, "final_amount"), close_completed, get(r, "notes")
        )
        details.insert(0, f"{status.value}, total ${total:,.2f}")
        if get(r, "pr_date") and parse_date(get(r, "pr_date")) is None:
            details.append(f"PR DATE '{get(r, 'pr_date')}' not understood; today's date will be used.")
        changes.append(Change("add", pr, desc or "(no description)", details, n))
    plan = ImportPlan("pr_log", {f: rows[hdr][i] for f, i in cols.items()}, changes)
    return plan


CANCELLED_RE = re.compile(r"cancel+ed|cancellation", re.IGNORECASE)


def looks_cancelled(received: str, notes: str) -> bool:
    """The log has no status column. A cancelled order says so in the Received cell ("Order Canceled")
    or in the newest note (notes are newest first, so the first line)."""
    first_note = (notes.splitlines() or [""])[0][:300]
    return bool(CANCELLED_RE.search(received) or CANCELLED_RE.search(first_note))


def _status_for(received: str, po: str, final: str, close_completed: bool, notes: str = "") -> RequestStatus:
    if parse_dates(received):  # a received date wins: "cancel" in the notes may be one line item or a backorder
        return RequestStatus.CLOSED if close_completed else RequestStatus.RECEIVED
    if looks_cancelled(received, notes):
        return RequestStatus.CANCELLED
    if po or parse_amount(final) is not None:
        return RequestStatus.ORDERED
    return RequestStatus.APPROVED


def _placeholder_user(db: Session, raw: str) -> User:
    first, last = split_name(raw) if raw else ("Unknown", "requestor")
    base = re.sub(r"[^a-z0-9.]", "", f"{first}.{last}".lower()).strip(".") or "unknown"
    email, n = f"{base}@{PLACEHOLDER_DOMAIN}", 1
    while db.scalar(select(User).where(func.lower(User.email) == email)):
        n += 1
        email = f"{base}{n}@{PLACEHOLDER_DOMAIN}"
    u = User(email=email, display_name=f"{first} {last}".strip(), is_active=False)
    db.add(u)
    db.flush()
    return u


def apply_pr_log(
    db: Session, rows: list[list[str]], admin: User, filename: str, *, close_completed: bool = True
) -> ImportPlan:
    plan = plan_pr_log(db, rows, close_completed=close_completed)
    hdr, cols = _header(rows)
    ctx = _context(db)
    by_pr = {}
    for r in rows[hdr + 1 :]:
        i = cols["pr_number"]
        if i < len(r) and r[i].strip():
            by_pr.setdefault(r[i].strip(), r)

    def get(r: list[str], f: str) -> str:
        i = cols.get(f)
        return r[i].strip() if i is not None and i < len(r) else ""

    max_seq: dict[int, int] = {}
    max_po: dict[int, int] = {}
    for c in plan.changes:
        if c.action != "add":
            continue
        r = by_pr[c.number]
        who = get(r, "requestor")
        requestor = next((ctx.users[k] for k in name_keys(who) if k in ctx.users), None) if who else None
        if requestor is None:
            requestor = _placeholder_user(db, who)
            for k in name_keys(requestor.display_name):
                ctx.users[k] = requestor

        project = None
        if get(r, "project"):
            project = ctx.projects.get(get(r, "project"))
            if project is None:
                project = Project(
                    number=get(r, "project"),
                    name=get(r, "program") or get(r, "project"),
                    program_name=get(r, "program"),
                    is_active=False,
                )
                db.add(project)
                ctx.projects[project.number] = project
        account = None
        acct_no = get(r, "account")
        if acct_no:
            account = ctx.accounts.get(acct_no)
            if account is None:
                ct = CostType.DIRECT if acct_no.startswith("5") or project is not None else CostType.INDIRECT
                account = Account(cost_type=ct, number=acct_no, name="Imported from PR Log", is_active=False)
                db.add(account)
                ctx.accounts[acct_no] = account
        cost_type = CostType.DIRECT if project is not None else (account.cost_type if account else CostType.INDIRECT)

        # The log can list several codes ("SB; SDB", "SB, WOSB"); keep the known ones, in order.
        codes = [c for c in re.split(r"[;,/\s]+", get(r, "business_size").upper()) if c in BusinessSize.__members__]
        size = "; ".join(dict.fromkeys(codes))
        vendor = None
        vname = get(r, "vendor")
        if vname:
            vendor = ctx.vendors.get(_norm(vname))
            if vendor is None:
                vendor = Vendor(name=vname[:200], business_size=size, notes=f"Added from PR Log import ({filename}).")
                db.add(vendor)
                ctx.vendors[_norm(vname)] = vendor

        total = parse_amount(get(r, "pr_total")) or Decimal("0")
        final = parse_amount(get(r, "final_amount"))
        pr_date = parse_date(get(r, "pr_date")) or datetime.now(UTC).date()
        received = parse_dates(get(r, "received"))
        status = _status_for(
            get(r, "received"), get(r, "po_number"), get(r, "final_amount"), close_completed, get(r, "notes")
        )
        buyer = None
        pb = get(r, "processed_by")
        if pb:
            matches = ctx.admins_by_last.get(_norm(split_name(pb)[1]), [])
            buyer = matches[0] if len(matches) == 1 else None

        submitted = datetime(pr_date.year, pr_date.month, pr_date.day, tzinfo=UTC)
        req = PurchaseRequest(
            pr_number=c.number,
            title=(get(r, "description") or "(imported PR)")[:200],
            requestor=requestor,
            status=status,
            cost_type=cost_type,
            project=project,
            account=account,
            approval_round=0,
            approved_basis_total=total,
            round_basis_total=total,
            po_number=get(r, "po_number")[:100],
            final_order_amount=final,
            vendor=vname[:200],
            vendor_record=vendor,
            business_size=size or (vendor.business_size if vendor else ""),
            order_method=get(r, "method")[:100],
            confirmation_number=get(r, "confirmation")[:100],
            received_dates=get(r, "received")[:200],
            buyer=buyer,
            submitted_at=submitted,
            approved_at=submitted,
            imported_from=filename[:200],
            special_instructions=f"Imported from the PR Log ({filename}). Approvals were recorded outside the tracker.",
        )
        req.lines.append(
            LineItem(
                position=1,
                description=get(r, "description") or "(imported PR)",
                quantity=Decimal("1"),
                unit_of_measure="LOT",
                unit_price=total,
            )
        )
        if status in (RequestStatus.ORDERED, RequestStatus.RECEIVED, RequestStatus.CLOSED):
            req.ordered_at = submitted
        if received:
            when = received[-1]
            req.received_at = datetime(when.year, when.month, when.day, tzinfo=UTC)
            req.receipts.append(
                Receipt(
                    line=req.lines[0],
                    quantity=Decimal("1"),
                    received_on=when,
                    recorded_by_id=admin.id,
                    note=f"Received date(s) from PR Log: {get(r, 'received')}",
                    on_behalf_reason="Imported from PR Log history",
                )
            )
        if status == RequestStatus.CLOSED:
            req.closed_at = req.received_at
        db.add(req)
        db.flush()
        note_bits = [get(r, "notes")]
        if get(r, "program_ref") and get(r, "program_ref").upper() not in ("N/A", "NONE"):
            note_bits.append(f"Program PR reference: {get(r, 'program_ref')}")
        if pb and buyer is None:
            note_bits.append(f"Processed by: {pb}")
        if get(r, "program") and project is None:
            note_bits.append(f"Program: {get(r, 'program')}")
        body = " | ".join(b for b in note_bits if b)
        if body:
            db.add(Note(request_id=req.id, author_id=admin.id, body=f"[PR Log] {body}"))
        audit(
            db,
            req,
            admin,
            "imported",
            f"Imported from PR Log {filename}, row {c.row}",
            row={rows[hdr][i]: (r[i] if i < len(r) else "") for i in range(len(rows[hdr]))},
        )
        m = re.match(r"(\d+)-(\d{2})$", c.number)
        if m:
            fy = 2000 + int(m[2])
            max_seq[fy] = max(max_seq.get(fy, 0), int(m[1]))
        pm = PO_NUMBER_RE.match(get(r, "po_number"))
        if pm:
            max_po[int(pm[1])] = max(max_po.get(int(pm[1]), 0), int(pm[2]))
    # New POs must not reuse imported PO numbers (2025-001 style).
    for fy, seq in max_po.items():
        pc = db.get(NumberCounter, ("po", fy))
        if pc is None:
            db.add(NumberCounter(kind="po", fiscal_year=fy, next_value=seq + 1))
        elif pc.next_value <= seq:
            pc.next_value = seq + 1
    # New PRs must not reuse imported numbers.
    for fy, seq in max_seq.items():
        counter = db.get(PrCounter, fy)
        if counter is None:
            db.add(PrCounter(fiscal_year=fy, next_value=seq + 1))
        elif counter.next_value <= seq:
            counter.next_value = seq + 1
    db.flush()
    audit(
        db,
        None,
        admin,
        "pr_log_imported",
        f"PR Log {filename}: {plan.count('add')} imported, {plan.count('skip')} skipped",
    )
    return plan


# --------------------------------------------------------------------------- old Excel PR form


def draft_from_pr_form(db: Session, data: bytes, filename: str, user: User) -> tuple[PurchaseRequest, list[str]]:
    """Create a draft from a filled-in PR Request Form (.xlsx). Returns (draft, notes for the user)."""
    if Path(filename).suffix.lower() != ".xlsx":
        raise ImportFileError("Upload the filled-in PR Request Form as an .xlsx file.")
    from openpyxl import load_workbook

    check_workbook_size(data)
    try:
        wb = load_workbook(io.BytesIO(data), data_only=True)
    except Exception as e:  # corrupt or not really xlsx
        raise ImportFileError(f"Can't open the Excel file ({type(e).__name__}).") from e
    ws = wb["PR Request Form"] if "PR Request Form" in wb.sheetnames else None
    if ws is None:
        raise ImportFileError("This workbook has no 'PR Request Form' sheet. Use the old PR form template.")

    def cell(ref: str) -> str:
        v = ws[ref].value
        if v is None:
            return ""
        if isinstance(v, float) and v.is_integer():
            return str(int(v))
        return str(v).strip()

    header_row = next((r for r in range(1, 20) if "item description" in cell(f"B{r}").lower()), None)
    if header_row is None:
        raise ImportFileError("Couldn't find the line-item table ('Item Description' column) on the form.")
    notes: list[str] = []
    req = PurchaseRequest(
        requestor=user, title="", cost_type=CostType.INDIRECT, status=RequestStatus.DRAFT, imported_from=filename[:200]
    )
    accounts = {a.number: a for a in db.scalars(select(Account).where(Account.is_active.is_(True))).all()}
    projects = {p.number: p for p in db.scalars(select(Project).where(Project.is_active.is_(True))).all()}
    locations = db.scalars(select(Location).where(Location.is_active.is_(True))).all()
    support = wb["Supporting Detail"] if "Supporting Detail" in wb.sheetnames else None
    row = header_row + 1
    pos = 0
    item_numbers: list[str] = []  # the form's "Item No." for each line, to match pictures
    while row < header_row + 60:
        if "subtotal" in cell(f"I{row}").lower():
            break
        desc = cell(f"B{row}")
        if desc and desc != "0":
            pos += 1
            qty = parse_amount(cell(f"K{row}")) or Decimal("1")
            price = parse_amount(cell(f"L{row}")) or Decimal("0")
            li = LineItem(
                position=pos,
                description=desc,
                part_number=cell(f"C{row}")[:200],
                vendor=cell(f"D{row}")[:200],
                quantity=qty,
                unit_of_measure="EA",
                unit_price=price,
            )
            if support is not None:
                for srow in support.iter_rows(min_row=2):
                    if srow and str(srow[0].value).strip() == cell(f"A{row}"):
                        # The link is usually a hyperlink behind text such as "HPE Morpheus Software | HPE".
                        link = srow[3] if len(srow) > 3 else None
                        target = (link.hyperlink.target if link is not None and link.hyperlink else "") or ""
                        text = str(link.value or "") if link is not None else ""
                        url = target if target.startswith("http") else (text if text.startswith("http") else "")
                        li.url = url[:2000]
                        li.notes = str(srow[4].value or "") if len(srow) > 4 else ""
            req.lines.append(li)
            item_numbers.append(cell(f"A{row}"))
            if not req.deliver_to_poc:
                req.deliver_to_poc = cell(f"E{row}")[:200]
                req.technical_poc = cell(f"G{row}")[:200]
                loc_txt = cell(f"F{row}").lower()
                req.location = next(
                    (
                        loc
                        for loc in locations
                        if loc_txt
                        and (
                            loc.name.lower() in loc_txt
                            or loc_txt in loc.name.lower()
                            or ("remote" in loc_txt and loc.is_remote)
                        )
                    ),
                    None,
                )
                ind, proj, dacct = cell(f"H{row}"), cell(f"I{row}"), cell(f"J{row}")
                if proj or dacct:
                    req.cost_type = CostType.DIRECT
                    pnum = proj.rsplit(" - ", 1)[-1].strip() if proj else ""
                    req.project = projects.get(pnum)
                    if proj and req.project is None:
                        notes.append(f"Project '{proj}' isn't an active project; choose it on the form.")
                    m = ACCOUNT_RE.search(dacct)
                    req.account = accounts.get(m[1]) if m else None
                elif ind:
                    m = ACCOUNT_RE.search(ind)
                    req.account = accounts.get(m[1]) if m else None
                if (ind or dacct) and req.account is None:
                    notes.append(f"Account '{ind or dacct}' wasn't matched; choose it on the form.")
        row += 1
    if not req.lines:
        raise ImportFileError("The form has no line items filled in.")
    pictures = _form_pictures(data, support)  # may refuse an oversize set; do it before anything is saved
    for r in range(row, row + 6):
        label = cell(f"I{r}").lower()
        if "shipping" in label:
            req.shipping = parse_amount(cell(f"M{r}")) or Decimal("0")
        elif "tax" in label:
            req.sales_tax = parse_amount(cell(f"M{r}")) or Decimal("0")
    for r in range(row, row + 12):
        if "special instructions" in cell(f"A{r}").lower():
            req.special_instructions = cell(f"A{r + 1}")
            break
    req.title = req.lines[0].description[:200] + (f" (+{len(req.lines) - 1} more)" if len(req.lines) > 1 else "")
    db.add(req)
    db.flush()
    audit(db, req, user, "created", f"Draft created from Excel PR form {filename}", lines=len(req.lines))
    # HR step 2 uploads the Excel portion with the request: keep the original form as a file, and
    # each item's picture from the Supporting Detail sheet as a photo on that line.
    _store(
        db,
        req,
        user,
        data,
        Path(filename).name[:200] or "PR form.xlsx",
        "Excel PR form",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    added = 0
    for li, item in zip(req.lines, item_numbers, strict=True):
        for n, (img, ext) in enumerate(pictures.get(item, []), start=1):
            _store(db, req, user, img, f"item-{item}-picture-{n}.{ext}", "Photo", f"image/{ext}", li)
            added += 1
    if added:
        notes.append(f"{added} item picture(s) from the Supporting Detail sheet were added as line photos.")
    notes.append("Still needed before submitting: need-by date, category, and how the vendor was chosen.")
    return req, notes


_NS = {
    "main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
    "xdr": "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
}
MAX_PICTURE_BYTES = 5 * 1024 * 1024


def _form_pictures(data: bytes, support) -> dict[str, list[tuple[bytes, str]]]:  # type: ignore[no-untyped-def]
    """Pictures pasted on the Supporting Detail sheet, by the Item No. of the row they sit on.

    Read straight from the .xlsx package (openpyxl drops pictures unless Pillow is installed).
    Only real PNG/JPEG/GIF images are kept, checked by content. Anything unexpected is skipped:
    a missing picture must never stop the draft being created."""
    import posixpath
    import zipfile

    from defusedxml import DefusedXmlException
    from defusedxml import ElementTree as ET  # noqa: N817  (rejects entity tricks in uploaded files)

    out: dict[str, list[tuple[bytes, str]]] = {}
    count = total = 0
    if support is None:
        return out

    def rels(z: zipfile.ZipFile, part: str) -> dict[str, str]:
        d, b = posixpath.split(part)
        name = posixpath.join(d, "_rels", b + ".rels")
        if name not in z.namelist():
            return {}
        root = ET.fromstring(z.read(name))
        out = {}
        for r in root.findall("rel:Relationship", _NS):
            t = r.get("Target", "")
            # Excel writes paths relative to the part; some tools write them from the package root.
            out[r.get("Id", "")] = t.lstrip("/") if t.startswith("/") else posixpath.normpath(posixpath.join(d, t))
        return out

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            wb = ET.fromstring(z.read("xl/workbook.xml"))
            wb_rels = rels(z, "xl/workbook.xml")
            sheet_part = next(
                (
                    wb_rels.get(sh.get(f"{{{_NS['r']}}}id", ""), "")
                    for sh in wb.findall("main:sheets/main:sheet", _NS)
                    if sh.get("name") == support.title
                ),
                "",
            )
            for drawing in rels(z, sheet_part).values():
                if "/drawings/" not in drawing or drawing not in z.namelist():
                    continue
                d_rels = rels(z, drawing)
                root = ET.fromstring(z.read(drawing))
                for anchor in list(root):
                    row_el = anchor.find("xdr:from/xdr:row", _NS)
                    blip = anchor.find(".//a:blip", _NS)
                    if row_el is None or blip is None or row_el.text is None:
                        continue
                    media = d_rels.get(blip.get(f"{{{_NS['r']}}}embed", ""), "")
                    if media not in z.namelist() or z.getinfo(media).file_size > MAX_PICTURE_BYTES:
                        continue
                    count += 1
                    total += z.getinfo(media).file_size
                    if count > MAX_FORM_PICTURES or total > MAX_FORM_PICTURE_TOTAL_BYTES:
                        raise ImportFileError(
                            f"The form has too many or too large pictures (at most {MAX_FORM_PICTURES}, "
                            f"{MAX_FORM_PICTURE_TOTAL_BYTES // (1024 * 1024)} MB in total). Remove some and retry."
                        )
                    img = z.read(media)
                    ext = (
                        "png"
                        if img.startswith(b"\x89PNG")
                        else "jpeg"
                        if img.startswith(b"\xff\xd8\xff")
                        else "gif"
                        if img[:6] in (b"GIF87a", b"GIF89a")
                        else ""
                    )
                    if not ext:
                        continue
                    item = str(support.cell(row=int(row_el.text) + 1, column=1).value or "").strip()
                    out.setdefault(item.removesuffix(".0"), []).append((img, ext))
    except (KeyError, ValueError, zipfile.BadZipFile, ET.ParseError, DefusedXmlException):
        return out
    return out


def _store(
    db: Session,
    req: PurchaseRequest,
    user: User,
    data: bytes,
    name: str,
    category: str,
    content_type: str,
    line: LineItem | None = None,
) -> None:
    from app.models import Attachment
    from app.storage import save_bytes

    key, size, sha = save_bytes(data)
    db.add(
        Attachment(
            request_id=req.id,
            line_item_id=line.id if line else None,
            category=category,
            filename=name,
            content_type=content_type,
            size_bytes=size,
            sha256=sha,
            storage_key=key,
            uploaded_by_id=user.id,
        )
    )
    audit(db, req, user, "file_uploaded", f"Uploaded {name} ({category}) from the Excel PR form", sha256=sha, size=size)
