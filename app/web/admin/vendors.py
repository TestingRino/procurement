"""Admin vendor list and register: SAM.gov checks, their history and evidence (procedure step 8)."""

from __future__ import annotations

from datetime import timedelta

from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from app import workflow as wf
from app.auth import admin_user
from app.config import get_settings
from app.db import get_db
from app.models import (
    BusinessSize,
    User,
    Vendor,
    VendorCheck,
)
from app.sam import register
from app.storage import path_for
from app.web.admin.shared import (
    csrf,
    router,
)
from app.web.common import (
    flash,
    make_pager,
    opt_int,
    parse_date,
    redirect,
    render,
)

# --------------------------------------------------------------------------- vendors


FILTERS = {"flag": "Flag", "review": "Review", "due": "Due for a check", "expiring": "Registration expired or expiring"}


def _filtered(db: Session, query, show: str):  # type: ignore[no-untyped-def]
    s = wf.get_app_settings(db)
    if show in ("flag", "review"):
        return query.where(Vendor.sam_result == FILTERS[show])
    if show == "due":
        cutoff = wf.today() - timedelta(days=s.sam_recheck_days)
        return query.where(
            Vendor.is_active.is_(True), or_(Vendor.sam_checked_on.is_(None), Vendor.sam_checked_on <= cutoff)
        )
    if show == "expiring":
        return query.where(Vendor.sam_expires_on <= wf.today() + timedelta(days=s.sam_expiry_warn_days))
    return query


def sam_mode() -> str:
    """ "demo", "live", or "" when automatic SAM.gov checks are not configured."""
    s = get_settings()
    return "demo" if s.sam_demo else "live" if s.sam_api_key else ""


@router.get("/vendors")
def vendors(
    request: Request,
    q: str = "",
    show: str = "",
    page: str = "",
    user: User = Depends(admin_user),  # type: ignore[no-untyped-def]
    db: Session = Depends(get_db),
):
    query = select(Vendor)
    if q.strip():
        like = f"%{q.strip()}%"
        query = query.where(or_(Vendor.name.ilike(like), Vendor.uei.ilike(like), Vendor.cage.ilike(like)))
    query = _filtered(db, query, show if show in FILTERS else "")
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    pager = make_pager(total, opt_int(page), {"q": q.strip(), "show": show}, size=100)
    rows = db.scalars(query.order_by(Vendor.is_active.desc(), Vendor.name).offset(pager["offset"]).limit(100)).all()
    s = wf.get_app_settings(db)
    return render(
        request, "admin/vendors.html", user=user, rows=rows, pager=pager, q=q.strip(), show=show, filters=FILTERS,
        sizes=list(BusinessSize), today=wf.today(), stale_before=wf.today() - timedelta(days=s.sam_check_max_age_days),
        max_age=s.sam_check_max_age_days, settings=s, sam_mode=sam_mode(),
    )  # fmt: skip


@router.post("/vendors", dependencies=csrf)
async def save_vendor(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    f = await request.form()
    vid = opt_int(f.get("id"))
    v = db.get(Vendor, vid) if vid else Vendor()
    name = str(f.get("name", "")).strip()[:200]
    if not name:
        flash(request, "Vendor name is required.", "error")
        return redirect("/admin/vendors")
    dup = db.scalar(select(Vendor).where(func.lower(Vendor.name) == name.lower(), Vendor.id != (vid or 0)))
    if dup is not None:
        flash(request, f"A vendor named {dup.name} already exists.", "error")
        return redirect("/admin/vendors")
    before = (v.sam_checked_on, v.sam_excluded)
    looked_up_by = _lookup_identity(v)
    errors: list[str] = []
    expires = parse_date(f.get("sam_expires_on"), "SAM registration expires", errors)
    codes = [c for c in f.getlist("business_size") if c in BusinessSize.__members__]
    if "LB" in codes and len(codes) > 1:
        errors.append("A large business (LB) can't also be small or socio-economic; pick LB alone.")
    if errors:
        flash(request, " ".join(errors), "error")
        return redirect("/admin/vendors")
    v.name = name
    v.uei = str(f.get("uei", "")).strip().upper()[:12]
    v.cage = str(f.get("cage", "")).strip().upper()[:5]
    v.business_size = "; ".join(c for c in BusinessSize.__members__ if c in codes)  # e.g. "SB; WOSB"
    v.sam_expires_on = expires
    v.notes = str(f.get("notes", "")).strip()
    v.sam_excluded = f.get("sam_excluded") == "on"
    v.is_active = f.get("is_active") == "on" if vid else True
    # A SAM.gov result belongs to what it was looked up by: a new UEI or CAGE means another entity.
    cleared = bool(vid) and _lookup_identity(v) != looked_up_by and bool(v.sam_result or v.sam_checked_on)
    if cleared:
        v.sam_result, v.sam_reasons, v.sam_checked_on = "", "", None
    if f.get("sam_checked_today") == "on":
        v.sam_checked_on = wf.today()
    if not vid:
        db.add(v)
    db.flush()
    wf.audit(
        db,
        None,
        user,
        "vendor_saved",
        f"Vendor {v.name} saved",
        uei=v.uei,
        business_size=v.business_size,
        sam_checked_on=[before[0], v.sam_checked_on],
        sam_excluded=[before[1], v.sam_excluded],
        sam_expires_on=v.sam_expires_on,
        sam_result_cleared=cleared,
    )
    db.commit()
    flash(request, f"Saved vendor {v.name}.", "success")
    if cleared:
        flash(
            request,
            "What this vendor is looked up by changed, so its SAM.gov result was cleared. Check it again.",
            "error",
        )
    return redirect("/admin/vendors")


def _lookup_identity(v: Vendor) -> tuple[str, str, str]:
    """What a SAM.gov lookup uses for this vendor: UEI, else CAGE, else the name (REQ-020)."""
    uei, cage = (v.uei or "").upper(), (v.cage or "").upper()
    return uei, cage, "" if uei or cage else (v.name or "").strip().lower()


# --------------------------------------------------------------------------- SAM.gov register


def _vendor(db: Session, vid: int) -> Vendor:
    v = db.get(Vendor, vid)
    if v is None:
        raise HTTPException(status_code=404)
    return v


@router.post("/vendors/{vid}/sam-check", dependencies=csrf)
def sam_check(vid: int, request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    """Check one vendor in SAM.gov now (a blocking call of a few seconds, run off the event loop)."""
    v = _vendor(db, vid)
    try:
        row = register.run_check(db, v, user)
    except wf.WorkflowError as e:
        db.rollback()
        flash(request, str(e), "error")
        return redirect("/admin/vendors")
    db.commit()
    detail = "" if row.result == "Clear" else ": " + "; ".join(row.reasons)
    flash(request, f"SAM.gov check of {v.name}: {row.result}{detail}", "success" if row.result == "Clear" else "error")
    return redirect(f"/admin/vendors/{v.id}")


@router.get("/vendors/{vid}")
def vendor_history(vid: int, request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    v = _vendor(db, vid)
    checks = db.scalars(
        select(VendorCheck)
        .where(VendorCheck.vendor_id == v.id)
        .order_by(VendorCheck.checked_at.desc(), VendorCheck.id.desc())
        .options(selectinload(VendorCheck.checked_by))
    ).all()
    return render(request, "admin/vendor.html", user=user, v=v, checks=checks, sam_mode=sam_mode())


@router.get("/vendors/{vid}/checks/{cid}/files/{n}")
def evidence(vid: int, cid: int, n: int, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    check = db.get(VendorCheck, cid)
    if check is None or check.vendor_id != vid or not 0 <= n < len(check.evidence):
        raise HTTPException(status_code=404)
    entry = check.evidence[n]
    path = path_for(entry["key"])
    if not path.is_file():
        raise HTTPException(status_code=410, detail="File is missing from storage; tell an admin.")
    name = f"sam-{check.checked_at:%Y%m%d}-vendor{vid}-{entry['name']}"
    return FileResponse(
        path, filename=name, media_type="application/octet-stream", content_disposition_type="attachment"
    )


@router.post("/vendors/sam-settings", dependencies=csrf)
def sam_settings(  # type: ignore[no-untyped-def]
    request: Request,
    warn_days: str = Form(""),
    recheck_days: str = Form(""),
    daily_limit: str = Form(""),
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    vals = [opt_int(x) for x in (warn_days, recheck_days, daily_limit)]
    if None in vals or not (0 <= vals[0] <= 365 and 1 <= vals[1] <= 3650 and 0 <= vals[2] <= 500):
        flash(request, "Expiry warning 0–365 days, re-check age 1–3,650 days, daily limit 0–500 checks.", "error")
        return redirect("/admin/vendors")
    s = wf.get_app_settings(db)
    before = [s.sam_expiry_warn_days, s.sam_recheck_days, s.sam_daily_check_limit]
    s.sam_expiry_warn_days, s.sam_recheck_days, s.sam_daily_check_limit = vals
    wf.audit(db, None, user, "sam_settings_changed", "SAM.gov check settings changed", before=before, after=vals)
    db.commit()
    flash(request, "SAM.gov check settings saved.", "success")
    return redirect("/admin/vendors")
