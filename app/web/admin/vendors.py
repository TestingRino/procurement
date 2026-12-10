"""Admin vendor list."""

from __future__ import annotations

from datetime import timedelta

from fastapi import Depends, Request
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app import workflow as wf
from app.auth import admin_user
from app.db import get_db
from app.models import (
    BusinessSize,
    User,
    Vendor,
)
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


@router.get("/vendors")
def vendors(
    request: Request,
    q: str = "",
    page: str = "",
    user: User = Depends(admin_user),  # type: ignore[no-untyped-def]
    db: Session = Depends(get_db),
):
    query = select(Vendor)
    if q.strip():
        like = f"%{q.strip()}%"
        query = query.where(or_(Vendor.name.ilike(like), Vendor.uei.ilike(like), Vendor.cage.ilike(like)))
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    pager = make_pager(total, opt_int(page), {"q": q.strip()}, size=100)
    rows = db.scalars(query.order_by(Vendor.is_active.desc(), Vendor.name).offset(pager["offset"]).limit(100)).all()
    max_age = wf.get_app_settings(db).sam_check_max_age_days
    return render(
        request,
        "admin/vendors.html",
        user=user,
        rows=rows,
        pager=pager,
        q=q.strip(),
        sizes=list(BusinessSize),
        today=wf.today(),
        stale_before=wf.today() - timedelta(days=max_age),
        max_age=max_age,
    )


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
    )
    db.commit()
    flash(request, f"Saved vendor {v.name}.", "success")
    return redirect("/admin/vendors")
