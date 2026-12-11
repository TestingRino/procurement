"""The vendor register: check a vendor in SAM.gov, file the evidence, update the vendor (procedure step 8).

A check reports; people decide. Each one adds a VendorCheck row and an audit event, and updates the
vendor's SAM fields: the last-checked date only when both lookups worked, the registration expiry and
exclusion status from SAM.gov, UEI and CAGE only when blank (a listed value SAM.gov disagrees with gets
Review instead). Callers commit.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import date, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import User, Vendor
from app.sam import demo, sam
from app.sam.assess import Check, assess
from app.sam.models import VendorCheck
from app.storage import save_bytes
from app.workflow import WorkflowError, audit, get_app_settings, local_date, now, today

Source = tuple[sam.Getter, str, str]  # (getter, "live" or "demo", API key to scrub from what is saved)


def configured() -> bool:
    """True when checks can run: demo mode, or an API key."""
    s = get_settings()
    return s.sam_demo or bool(s.sam_api_key)


def sam_source() -> Source:
    """The getter for the configured mode: fictional data (PT_SAM_DEMO) or SAM.gov with PT_SAM_API_KEY."""
    s = get_settings()
    if s.sam_demo:
        return demo.getter(today()), "demo", ""
    if not s.sam_api_key:
        raise WorkflowError(
            "Automatic SAM.gov checks need an API key (PT_SAM_API_KEY) from a user with a role in the "
            "company's SAM.gov registration. Until then, check SAM.gov by hand and record it on the vendor."
        )
    return sam.live_getter(s.sam_api_key), "live", s.sam_api_key


def run_check(db: Session, vendor: Vendor, actor: User | None, source: Source | None = None) -> VendorCheck:
    """Check one vendor in SAM.gov now. ``actor`` is None for the daily re-check."""
    get, kind, key = source or sam_source()
    query = sam.Vendor(vendor.id, vendor.name, vendor.uei, vendor.cage)
    host = get_settings().sam_api_host
    found = sam.find_entity(get, query, host)
    excluded = sam.find_exclusions(get, query, found, host)
    at = now()
    evidence = [
        _store_lookup(name, lk, at, kind, key) for name, lk in (("entity.json", found), ("exclusions.json", excluded))
    ]
    evidence += _store_pdf(get, found)
    check = assess(found, excluded, local_date(at), get_app_settings(db).sam_expiry_warn_days, query)
    ok = not (found.error or excluded.error)
    row = _record(vendor, actor, check, ok, evidence, at, kind, key)
    _update_vendor(vendor, check, ok, _is_excluded(found, excluded), key)
    db.add(row)
    audit(db, None, actor, "vendor_sam_check", f"SAM.gov check of {vendor.name}: {check.result}",
          vendor_id=vendor.id, result=check.result, reasons=row.reasons, source=kind)  # fmt: skip
    return row


def _scrub(text: str, key: str) -> str:
    return text.replace(key, "[key removed]") if key else text


def _store(name: str, data: bytes) -> dict:
    stored, size, digest = save_bytes(data)
    return {"name": name, "key": stored, "size": size, "sha256": digest}


def _store_lookup(name: str, found: sam.Lookup, at: datetime, kind: str, key: str) -> dict:
    record = {"source": kind, "checked_at": at.isoformat(timespec="seconds"), "query": found.params}
    record |= {"status": found.status, "error": found.error, "response": found.data}
    return _store(name, _scrub(json.dumps(record, indent=2), key).encode() + b"\n")


def _store_pdf(get: sam.Getter, found: sam.Lookup) -> list[dict]:
    """The FAR/DFARS reps and certs PDF, when SAM.gov matched exactly one entity and links one."""
    records = sam.entities(found)
    link = sam.reps_pdf_link(records[0]) if len(records) == 1 else None
    if not link:
        return []
    status, body = get(link, {})
    return [_store("reps-and-certs.pdf", body)] if status == 200 and body.startswith(b"%PDF") else []


def _as_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _is_excluded(found: sam.Lookup, excluded: sam.Lookup) -> bool | None:
    """True or False when SAM.gov answered for this entity; None when it could not tell (name match)."""
    if found.error or excluded.error or "exclusionName" in excluded.params:
        return None
    records = sam.entities(found)
    flagged = len(records) == 1 and (records[0].get("entityRegistration") or {}).get("exclusionStatusFlag") == "Y"
    return flagged or bool((excluded.data or {}).get("totalRecords"))


def _record(vendor: Vendor, actor: User | None, check: Check, ok: bool, evidence: list[dict],
            at: datetime, kind: str, key: str) -> VendorCheck:  # fmt: skip
    return VendorCheck(
        vendor_id=vendor.id, checked_at=at, checked_by_id=actor.id if actor else None, source=kind,
        result=check.result, reasons=[_scrub(r, key) for r in check.reasons], lookup_ok=ok,
        legal_name=check.legal_name[:200], uei=check.uei[:12], cage=check.cage[:5],
        registration_status=check.status[:40], expires_on=_as_date(check.expires),
        exclusions=check.exclusions[:40], reps_certs=check.reps_certs[:40], evidence=evidence,
    )  # fmt: skip


def _update_vendor(vendor: Vendor, check: Check, ok: bool, excluded: bool | None, key: str) -> None:
    vendor.sam_result = check.result
    vendor.sam_reasons = _scrub("\n".join(check.reasons), key)
    if ok:  # a failed lookup is not a check, so the vendor stays due
        vendor.sam_checked_on = today()
    if expires := _as_date(check.expires):
        vendor.sam_expires_on = expires
    if excluded is not None:
        vendor.sam_excluded = excluded
    if check.uei and not vendor.uei:
        vendor.uei = check.uei[:12]
    if check.cage and not vendor.cage:
        vendor.cage = check.cage[:5]


# --------------------------------------------------------------------------- daily re-check


def checks_today(db: Session) -> int:
    """SAM.gov checks run today (UTC), by anyone: they all spend the API key's daily requests."""
    start = datetime.combine(today(), datetime.min.time(), tzinfo=now().tzinfo)
    return db.scalar(select(func.count()).select_from(VendorCheck).where(VendorCheck.checked_at >= start)) or 0


def due_vendors(db: Session, limit: int) -> Sequence[Vendor]:
    """Active vendors never checked, or last checked at least the re-check age ago; oldest first."""
    cutoff = today() - timedelta(days=get_app_settings(db).sam_recheck_days)
    query = select(Vendor).where(
        Vendor.is_active.is_(True), or_(Vendor.sam_checked_on.is_(None), Vendor.sam_checked_on <= cutoff)
    )
    return db.scalars(query.order_by(Vendor.sam_checked_on.asc().nulls_first(), Vendor.id).limit(limit)).all()


def run_due_checks(db: Session, source: Source | None = None, batch: int = 5) -> list[VendorCheck]:
    """Check up to ``batch`` due vendors, within what is left of today's check limit. Commits each one.

    Stops at the first failed lookup, so an outage or a bad key does not spend the day's limit."""
    room = get_app_settings(db).sam_daily_check_limit - checks_today(db)
    if room <= 0:
        return []
    source = source or sam_source()
    done = []
    for vendor in due_vendors(db, min(batch, room)):
        done.append(run_check(db, vendor, None, source))
        db.commit()
        if not done[-1].lookup_ok:
            break
    return done
