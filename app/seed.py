"""Starting reference data, taken from the 'Drop Down Detail' tab of the PR Request Form.

Loaded once by `python -m app.cli seed`. After that, admins maintain it in the app
(Admin → Reference data); re-running seed only adds rows that are missing.

Project and Program leads are NOT seeded: an admin sets them per project, and Direct requests
for a project with no lead stop at an "unassigned" step until they do.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Account, ApprovalGroup, CostType, Location, Project, PurchaseCategory, RouteKind, RouteRule
from app.workflow import get_app_settings

INDIRECT_ACCOUNTS = [
    ("G&A Office Supplies", "8050-300-300"),
    ("G&A Accountable Assets", "8050-500-100"),
    ("G&A Software Purchases", "8050-500-500"),
    ("G&A Software Licensing Fees", "8050-500-510"),
    ("OH-A Office Supplies", "7050-300-300"),
    ("OH-A Accountable Assets", "7050-500-100"),
    ("OH-A Software Purchases", "7050-500-500"),
    ("OH-A Software Licensing Fees", "7050-500-510"),
    ("OH-B Office Supplies (Remote)", "7150-300-300"),
    ("OH-B Accountable Assets", "7150-500-100"),
    ("OH-B Software Purchases (Remote)", "7150-500-500"),
    ("OH-B Software Licensing Fees (Remote)", "7150-500-510"),
    ("Unallowable - Employee Morale Exp", "9000-300-600"),
    ("OTHER - see Special Instructions", "OTHER"),
]

DIRECT_ACCOUNTS = [
    ("Direct Material", "5000-300-100"),
    ("Direct Equipment", "5000-400-100"),
    ("Direct Subcon", "5000-600-XXX"),
    ("Direct ODC", "5000-900-100"),
    ("OTHER - see Special Instructions", "OTHER"),
]

# (name, program, number)
PROJECTS = [
    ("5GITL CDA - ACRN AB", "5GITL", "211502.1.0001.AB.0001.00"),
    ("5GITL AFGSC - ACRN AE", "5GITL", "211502.1.0001.AE.0001.00"),
    ("5GITL AFGSC - ACRN AJ", "5GITL", "211502.1.0001.AJ.0001.00"),
    ("5GITL AFGSC - ACRN AK", "5GITL", "211502.1.0001.AK.0001.00"),
    ("5GITL AFGSC RES Net III - ACRN AL", "5GITL", "211502.1.0001.AL.0001.00"),
    ("SDA - STEC", "SDA", "240010.00.0001.AA.00"),
    ("SDA - Fusion", "SDA", "240010.00.1001.AB.00"),
    ("SDA - MLS", "SDA", "240010.00.1001.AC.00"),
    ("SSCR", "SSCR", "211503.1.0001.AJ.0001.00"),
    ("LED", "LED", "241001.0001.0001.00"),
    ("SADSR", "SADSR", "251001.1.000107AG.00"),
]

LOCATIONS = [
    ("Shreveport Office (SHV)", False),
    ("CO Springs Facility (COS)", False),
    ("Remote location - address in Special Instructions", True),
]

# "Procurement Management" reviews draft POs before they go to vendors (HR procedure step 14).
GROUPS = ["Finance", "HR / Executive", "Executive", "IT / Security", "Procurement Management"]

# Accounts whose purchases are property that must be asset-tagged.
ASSET_ACCOUNT_WORDS = ("Accountable Assets", "Direct Equipment")

# (category, review group or None). IT purchases get an IT / Security review before approvals
# (supply-chain risk, Section 889 prohibited telecom, SaaS authorization). DECISIONS #17.
CATEGORIES = [
    ("IT hardware", "IT / Security"),
    ("Software / SaaS / cloud service", "IT / Security"),
    ("Office supplies", None),
    ("Equipment (non-IT)", None),
    ("Services / subcontract", None),
    ("Training / conference / events", None),
    ("Other", None),
]

# Default routing (DECISIONS.md #5, #6). Edit in Admin → Routing.
RULES = {
    CostType.DIRECT: [
        (RouteKind.PROJECT_LEAD, "Project Lead", None),
        (RouteKind.PROGRAM_LEAD, "Program Lead", None),
        (RouteKind.GROUP, "Finance", "Finance"),
    ],
    CostType.INDIRECT: [
        (RouteKind.GROUP, "HR / Executive", "HR / Executive"),
        (RouteKind.GROUP, "Finance", "Finance"),
    ],
}


def seed(db: Session) -> list[str]:
    added: list[str] = []
    for ct, rows in ((CostType.INDIRECT, INDIRECT_ACCOUNTS), (CostType.DIRECT, DIRECT_ACCOUNTS)):
        for name, number in rows:
            if not db.scalar(
                select(Account).where(Account.cost_type == ct, Account.number == number, Account.name == name)
            ):
                db.add(
                    Account(
                        cost_type=ct,
                        name=name,
                        number=number,
                        requires_asset_tag=any(w in name for w in ASSET_ACCOUNT_WORDS),
                    )
                )
                added.append(f"account {name}")
    for name, program, number in PROJECTS:
        if not db.scalar(select(Project).where(Project.number == number)):
            db.add(Project(name=name, program_name=program, number=number))
            added.append(f"project {name}")
    for name, remote in LOCATIONS:
        if not db.scalar(select(Location).where(Location.name == name)):
            db.add(Location(name=name, is_remote=remote))
            added.append(f"location {name}")
    groups = {}
    for name in GROUPS:
        g = db.scalar(select(ApprovalGroup).where(ApprovalGroup.name == name))
        if g is None:
            g = ApprovalGroup(name=name)
            db.add(g)
            added.append(f"group {name}")
        groups[name] = g
    db.flush()
    for name, review in CATEGORIES:
        if not db.scalar(select(PurchaseCategory).where(PurchaseCategory.name == name)):
            db.add(
                PurchaseCategory(
                    name=name,
                    review_group=groups[review] if review else None,
                    review_label="IT / Security review" if review else "",
                )
            )
            added.append(f"category {name}")
    for ct, rules in RULES.items():
        if db.scalar(select(RouteRule).where(RouteRule.cost_type == ct)):
            continue  # never overwrite routing an admin has set
        for seq, (kind, label, group) in enumerate(rules, start=1):
            db.add(
                RouteRule(cost_type=ct, sequence=seq, kind=kind, label=label, group=groups[group] if group else None)
            )
        added.append(f"{ct.value} routing")
    s = get_app_settings(db)
    if s.threshold_group_id is None and s.threshold_amount is None:
        # Threshold group is set; the amount is left blank until Finance chooses one (DECISIONS #7).
        s.threshold_group_id = groups["Executive"].id
    if s.po_review_group_id is None:
        s.po_review_group_id = groups["Procurement Management"].id
        added.append("PO review by Procurement Management")
    db.commit()
    return added
