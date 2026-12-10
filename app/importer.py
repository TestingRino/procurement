"""Import projects and accounts from a Deltek Costpoint export (Vantagepoint headings also work).

How it works:
1. An admin exports the project or account list from Deltek to CSV or Excel (.xlsx).
2. The file is uploaded on Admin → Reference data → Import. Columns are matched by header name
   using the aliases below, so the usual Costpoint and Vantagepoint export headings work as-is.
3. A preview shows exactly what would be added, changed, deactivated or skipped. Nothing is
   written until the admin confirms.
4. Rows are matched to existing records by number (Project ID / Account ID). Existing records
   are updated in place, so old requests keep pointing at them. Nothing is ever deleted.
   Project Lead and Program Lead are only changed when the file has a lead email column.

The same code runs from the command line for scheduled imports:
`python -m app.cli import-reference projects export.csv [--apply] [--deactivate-missing]`.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Account, CostType, Project, User

MAX_ROWS = 20_000

# Header aliases, compared case-insensitively with spaces, underscores and dots removed.
# Costpoint: PROJ_ID, PROJ_NAME, ACTIVE_FL, ACCT_ID, ACCT_NAME. Vantagepoint: WBS1, Name, Status.
PROJECT_COLUMNS: dict[str, list[str]] = {
    "number": ["projectid", "projid", "projectnumber", "projectno", "projectcode", "project", "wbs1", "chargenumber"],
    "name": ["projectname", "projname", "name", "description", "projectdescription", "longname"],
    "program_name": ["program", "programname", "toplevelproject", "level1name", "contract", "contractname"],
    # Costpoint: only projects that allow charging should be selectable on a PR, so "Allow Charges"
    # (ALLOW_CHARGES_FL) counts as the active flag when there is no ACTIVE_FL column.
    "active": [
        "active",
        "activefl",
        "activeflag",
        "status",
        "projectstatus",
        "allowcharges",
        "allowchargesfl",
        "allowcharging",
    ],
    "project_lead_email": ["projectleademail", "projectmanageremail", "pmemail", "projectleadmail"],
    "program_lead_email": ["programleademail", "programmanageremail", "programleadmail"],
}
ACCOUNT_COLUMNS: dict[str, list[str]] = {
    "number": ["accountid", "acctid", "accountnumber", "accountno", "account", "glaccount"],
    "name": ["accountname", "acctname", "name", "description", "accountdescription"],
    "active": ["active", "activefl", "activeflag", "status"],
    "cost_type": ["costtype", "type", "directindirect", "accounttype"],
}
INACTIVE_VALUES = {"n", "no", "false", "0", "inactive", "i", "closed", "c", "dormant", "d"}


class ImportFileError(Exception):
    """The file can't be read or is missing required columns; the message says how to fix it."""


def _norm(h: object) -> str:
    return "".join(c for c in str(h or "").lower() if c.isalnum())


@dataclass
class Change:
    action: str  # add | update | unchanged | deactivate | skip
    number: str
    name: str
    details: list[str] = field(default_factory=list)
    row: int | None = None


@dataclass
class ImportPlan:
    kind: str
    columns: dict[str, str]  # our field -> header found in the file
    changes: list[Change]

    def count(self, action: str) -> int:
        return sum(1 for c in self.changes if c.action == action)

    @property
    def has_writes(self) -> bool:
        return any(c.action in ("add", "update", "deactivate") for c in self.changes)


# --------------------------------------------------------------------------- reading files


def read_table(filename: str, data: bytes) -> list[list[str]]:
    """Return all rows (header first) as strings from a .csv or .xlsx file."""
    ext = Path(filename).suffix.lower()
    if ext == ".csv" or ext == ".txt":
        text = None
        for enc in ("utf-8-sig", "cp1252"):  # Excel "CSV" saves are often Windows-1252
            try:
                text = data.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            raise ImportFileError("Can't read the file's text encoding. Save it from Excel as 'CSV UTF-8'.")
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=",\t;|")
        except csv.Error:
            dialect = csv.excel
        rows = [[c.strip() for c in r] for r in csv.reader(io.StringIO(text), dialect)]
    elif ext == ".xlsx":
        from openpyxl import load_workbook

        try:
            wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception as e:  # openpyxl raises many types for corrupt files
            raise ImportFileError(f"Can't open the Excel file ({type(e).__name__}). Re-save it as .xlsx or CSV.") from e
        ws = wb.worksheets[0]
        rows = []
        for r in ws.iter_rows(values_only=True):
            rows.append([_cell(v) for v in r])
            if len(rows) > MAX_ROWS + 50:
                break
        wb.close()
    else:
        raise ImportFileError("Upload a .csv or .xlsx file exported from Deltek.")
    rows = [r for r in rows if any(c for c in r)]
    if len(rows) > MAX_ROWS + 1:
        raise ImportFileError(f"The file has more than {MAX_ROWS} rows. Filter the Deltek export (e.g. active only).")
    return rows


def _cell(v: object) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _find_header(rows: list[list[str]], aliases: dict[str, list[str]]) -> tuple[int, dict[str, int]]:
    """Deltek reports often have title lines above the header; search the first 15 rows."""
    for i, row in enumerate(rows[:15]):
        normed = [_norm(c) for c in row]
        found: dict[str, int] = {}
        for fld, names in aliases.items():
            for alias in names:  # aliases are in priority order
                if alias in normed:
                    found[fld] = normed.index(alias)
                    break
        if "number" in found and "name" in found:
            return i, found
    raise ImportFileError(
        "Couldn't find the header row. The file needs a number column (e.g. 'Project ID' / 'PROJ_ID' or "
        "'Account ID' / 'ACCT_ID') and a name column (e.g. 'Project Name' / 'PROJ_NAME') in the first 15 rows."
    )


# --------------------------------------------------------------------------- planning


def plan_import(
    db: Session,
    kind: str,
    rows: list[list[str]],
    *,
    default_cost_type: CostType | None = None,
    deactivate_missing: bool = False,
) -> ImportPlan:
    if kind not in ("projects", "accounts"):
        raise ImportFileError("Choose projects or accounts.")
    aliases = PROJECT_COLUMNS if kind == "projects" else ACCOUNT_COLUMNS
    hdr_idx, cols = _find_header(rows, aliases)
    header = rows[hdr_idx]
    columns = {f: header[i] for f, i in cols.items()}
    if kind == "accounts" and "cost_type" not in cols and default_cost_type is None:
        raise ImportFileError("The file has no Direct/Indirect column; choose which type these accounts are.")

    def get(r: list[str], f: str) -> str:
        i = cols.get(f)
        return r[i].strip() if i is not None and i < len(r) else ""

    users_by_email = {u.email.lower(): u for u in db.scalars(select(User)).all()}
    changes: list[Change] = []
    seen: set[str] = set()
    for n, r in enumerate(rows[hdr_idx + 1 :], start=hdr_idx + 2):
        number, name = get(r, "number"), get(r, "name")
        if not number and not name:
            continue
        if not number or not name:
            changes.append(Change("skip", number, name, ["Missing number or name."], n))
            continue
        if len(number) > 100 or len(name) > 200:
            changes.append(Change("skip", number[:100], name[:200], ["Number or name too long."], n))
            continue
        if number in seen:
            changes.append(Change("skip", number, name, ["Duplicate number in the file; first row kept."], n))
            continue
        seen.add(number)
        active_raw = get(r, "active")
        active = _norm(active_raw) not in INACTIVE_VALUES if active_raw else True
        if kind == "projects":
            changes.append(
                _plan_project(
                    db,
                    n,
                    number,
                    name,
                    get(r, "program_name"),
                    active,
                    get(r, "project_lead_email"),
                    get(r, "program_lead_email"),
                    "program_name" in cols,
                    users_by_email,
                )
            )
        else:
            ct_raw = _norm(get(r, "cost_type"))
            if ct_raw.startswith("d"):
                ct = CostType.DIRECT
            elif ct_raw.startswith("i"):
                ct = CostType.INDIRECT
            elif default_cost_type is not None:
                ct = default_cost_type
            else:
                changes.append(
                    Change("skip", number, name, [f"Cost type '{get(r, 'cost_type')}' is not Direct or Indirect."], n)
                )
                continue
            changes.append(_plan_account(db, n, number, name, ct, active))

    if deactivate_missing:
        model = Project if kind == "projects" else Account
        existing = db.scalars(select(model).where(model.is_active.is_(True))).all()
        for obj in existing:
            if obj.number not in seen and obj.number != "OTHER":
                changes.append(Change("deactivate", obj.number, obj.name, ["Not in the Deltek file."]))
    return ImportPlan(kind, columns, changes)


def _plan_project(db, n, number, name, program, active, pl_email, gl_email, has_program, users):  # type: ignore[no-untyped-def]
    details: list[str] = []
    for label, email in (("Project lead", pl_email), ("Program lead", gl_email)):
        if email and email.lower() not in users:
            details.append(f"{label} {email} is not a user yet; add them on the Users page, then re-import.")
    p = db.scalar(select(Project).where(Project.number == number))
    if p is None:
        return Change("add", number, name, details + ([] if active else ["Added as inactive."]), n)
    diffs = []
    if p.name != name:
        diffs.append(f"name: {p.name} → {name}")
    if has_program and program != p.program_name:
        diffs.append(f"program: {p.program_name or '—'} → {program or '—'}")
    if p.is_active != active:
        diffs.append(f"active: {p.is_active} → {active}")
    for label, email, current in (
        ("project lead", pl_email, p.project_lead),
        ("program lead", gl_email, p.program_lead),
    ):
        u = users.get(email.lower()) if email else None
        if u is not None and (current is None or current.id != u.id):
            diffs.append(f"{label}: {current.display_name if current else '—'} → {u.display_name}")
    return Change("update" if diffs else "unchanged", number, name, diffs + details, n)


def _plan_account(db, n, number, name, ct, active):  # type: ignore[no-untyped-def]
    a = db.scalar(select(Account).where(Account.cost_type == ct, Account.number == number))
    if a is None:
        return Change("add", number, name, [f"{ct.value} account"] + ([] if active else ["Added as inactive."]), n)
    diffs = []
    if a.name != name:
        diffs.append(f"name: {a.name} → {name}")
    if a.is_active != active:
        diffs.append(f"active: {a.is_active} → {active}")
    return Change("update" if diffs else "unchanged", number, name, diffs, n)


# --------------------------------------------------------------------------- applying


def apply_import(
    db: Session,
    kind: str,
    rows: list[list[str]],
    *,
    default_cost_type: CostType | None = None,
    deactivate_missing: bool = False,
) -> ImportPlan:
    """Re-plan from the file (so the result matches the preview against current data) and write it.
    The caller audits and commits."""
    plan = plan_import(db, kind, rows, default_cost_type=default_cost_type, deactivate_missing=deactivate_missing)
    hdr_idx, cols = _find_header(rows, PROJECT_COLUMNS if kind == "projects" else ACCOUNT_COLUMNS)
    by_number = {}
    for r in rows[hdr_idx + 1 :]:
        i = cols["number"]
        if i < len(r) and r[i].strip() and r[i].strip() not in by_number:
            by_number[r[i].strip()] = r

    def get(r: list[str], f: str) -> str:
        i = cols.get(f)
        return r[i].strip() if i is not None and i < len(r) else ""

    for c in plan.changes:
        if c.action in ("skip", "unchanged"):
            continue
        if kind == "projects":
            if c.action == "deactivate":
                db.scalar(select(Project).where(Project.number == c.number)).is_active = False
                continue
            r = by_number[c.number]
            p = db.scalar(select(Project).where(Project.number == c.number))
            if p is None:
                p = Project(number=c.number)
                db.add(p)
            p.name = c.name
            if "program_name" in cols:
                p.program_name = get(r, "program_name")
            active_raw = get(r, "active")
            p.is_active = _norm(active_raw) not in INACTIVE_VALUES if active_raw else True
            for attr, f in (("project_lead_id", "project_lead_email"), ("program_lead_id", "program_lead_email")):
                email = get(r, f).lower()
                if email:
                    u = db.scalar(select(User).where(func.lower(User.email) == email))
                    if u is not None:
                        setattr(p, attr, u.id)
        else:
            if c.action == "deactivate":
                for a in db.scalars(select(Account).where(Account.number == c.number, Account.is_active.is_(True))):
                    a.is_active = False
                continue
            r = by_number[c.number]
            ct_raw = _norm(get(r, "cost_type"))
            ct = (
                CostType.DIRECT
                if ct_raw.startswith("d")
                else CostType.INDIRECT
                if ct_raw.startswith("i")
                else default_cost_type
            )
            a = db.scalar(select(Account).where(Account.cost_type == ct, Account.number == c.number))
            if a is None:
                a = Account(cost_type=ct, number=c.number)
                db.add(a)
            a.name = c.name
            active_raw = get(r, "active")
            a.is_active = _norm(active_raw) not in INACTIVE_VALUES if active_raw else True
        db.flush()
    return plan
