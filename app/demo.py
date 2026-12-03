"""Sample users for local development and demos (fictional people, example.com addresses)."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ApprovalGroup, Project, User

DEMO = [
    # email, name, roles, groups
    ("requestor@example.com", "Riley Requestor", "", []),
    ("projlead@example.com", "Pat ProjectLead", "", []),
    ("proglead@example.com", "Morgan ProgramLead", "", []),
    ("finance@example.com", "Frankie Finance", "finance_admin", ["Finance"]),
    ("hr@example.com", "Harper HR", "", ["HR / Executive"]),
    ("exec@example.com", "Emerson Exec", "", ["HR / Executive", "Executive"]),
    ("buyer@example.com", "Bailey Buyer", "procurement_admin", []),
    ("buyer2@example.com", "Blake Buyer", "procurement_admin", ["Procurement Management"]),
    ("itsec@example.com", "Indy ITSecurity", "", ["IT / Security"]),
    ("itsec2@example.com", "Ira ITSecurity", "", ["IT / Security"]),
]


def create_demo_users(db: Session) -> list[str]:
    out = []
    users = {}
    for email, name, roles, groups in DEMO:
        u = db.scalar(select(User).where(User.email == email))
        if u is None:
            u = User(email=email, display_name=name, roles=roles)
            db.add(u)
            out.append(f"created {email} ({roles or 'requestor'})")
        users[email] = u
        for gname in groups:
            g = db.scalar(select(ApprovalGroup).where(ApprovalGroup.name == gname))
            if g is not None and u not in g.members:
                g.members.append(u)
    db.flush()
    for p in db.scalars(select(Project)).all():
        p.project_lead_id = p.project_lead_id or users["projlead@example.com"].id
        p.program_lead_id = p.program_lead_id or users["proglead@example.com"].id
    db.commit()
    return out or ["demo users already present"]
