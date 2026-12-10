"""Admin users, passwords and out-of-office delegation."""

from __future__ import annotations

from fastapi import Depends, Form, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app import history_import
from app import workflow as wf
from app.auth import admin_user
from app.authority import check_approval_limit, check_roles
from app.config import get_settings
from app.db import get_db
from app.models import (
    User,
)
from app.web.admin.shared import (
    csrf,
    router,
)
from app.web.common import (
    flash,
    opt_int,
    parse_date,
    parse_money,
    redirect,
    render,
)

# --------------------------------------------------------------------------- users


@router.get("/users")
def users(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    rows = db.scalars(
        select(User)
        .order_by(User.is_active.desc(), User.display_name)
        .options(selectinload(User.groups), selectinload(User.delegate))
    ).all()
    return render(request, "admin/users.html", user=user, rows=rows, local_auth=get_settings().local_auth)


@router.post("/users", dependencies=csrf)
async def save_user(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    """Pre-create people (so they can be project leads before first sign-in) or deactivate them."""
    f = await request.form()
    uid = opt_int(f.get("id"))
    if uid:
        u = db.get(User, uid)
        if u is None:
            raise HTTPException(status_code=404)
        errors: list[str] = []
        limit = parse_money(f.get("approval_limit"), "Approval limit", errors)
        if errors:
            flash(request, " ".join(errors), "error")
            return redirect("/admin/users")
        try:
            check_approval_limit(db, user, u, limit)
        except wf.WorkflowError as e:
            flash(request, str(e), "error")
            return redirect("/admin/users")
        new_email = str(f.get("email", "")).strip().lower()
        if new_email and u.email.endswith("@" + history_import.PLACEHOLDER_DOMAIN):
            # Imported placeholder: set the real address so the person's first sign-in links to it.
            if "@" not in new_email or db.scalar(
                select(User).where(func.lower(User.email) == new_email, User.id != u.id)
            ):
                flash(request, f"{new_email} is not a valid, unused email address.", "error")
                return redirect("/admin/users")
            u.email = new_email
        u.is_active = f.get("is_active") == "on"
        u.display_name = str(f.get("display_name", u.display_name)).strip() or u.display_name
        old_limit, u.approval_limit = u.approval_limit, limit
        old_roles = u.roles
        if get_settings().local_auth and u.oid is None and u.id != user.id:
            # Local (non-SSO) accounts get their admin roles here; SSO users' roles come from Entra.
            # Nobody changes their own roles.
            picked = [r for r in ("procurement_admin", "finance_admin") if f.get(f"role_{r}") == "on"]
            try:
                check_roles(db, user, u, ",".join(picked))
            except wf.WorkflowError as e:
                db.rollback()
                flash(request, str(e), "error")
                return redirect("/admin/users")
            u.roles = ",".join(picked)
        wf.audit(
            db,
            None,
            user,
            "user_saved",
            f"User {u.email} saved",
            active=u.is_active,
            approval_limit=[old_limit, limit],
            roles=[old_roles, u.roles],
        )
    else:
        email = str(f.get("email", "")).strip().lower()
        name = str(f.get("display_name", "")).strip()
        if "@" not in email or not name:
            flash(request, "Email and name are required.", "error")
            return redirect("/admin/users")
        if db.scalar(select(User).where(func.lower(User.email) == email)):
            flash(request, f"{email} already exists.", "error")
            return redirect("/admin/users")
        db.add(User(email=email, display_name=name))
        wf.audit(db, None, user, "user_created", f"User {email} pre-created")
    db.commit()
    if get_settings().local_auth:
        flash(request, "Saved. Roles set here apply to local accounts; Entra users get theirs from Entra.", "success")
    else:
        flash(request, "Saved. Admin roles are managed in Entra ID app roles, not here.", "success")
    return redirect("/admin/users")


@router.post("/users/{uid}/password", dependencies=csrf)
def set_user_password(
    uid: int,
    request: Request,
    password: str = Form(""),  # type: ignore[no-untyped-def]
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    """Give someone a temporary local password; they must change it at their next sign-in."""
    from app.auth import set_local_password

    if not get_settings().local_auth:
        raise HTTPException(status_code=404)
    target = db.get(User, uid)
    if target is None:
        raise HTTPException(status_code=404)
    if target.id == user.id:
        flash(request, "Change your own password under Out of office → Change password.", "error")
        return redirect("/admin/users")
    problems = set_local_password(db, target, password, actor=user, temporary=True)
    if problems:
        db.rollback()
        flash(request, " ".join(problems), "error")
        return redirect("/admin/users")
    db.commit()
    flash(
        request,
        f"Temporary password set for {target.display_name}. Give it to them directly; "
        "they'll choose their own at first sign-in.",
        "success",
    )
    return redirect("/admin/users")


# --------------------------------------------------------------------------- delegation (admin on behalf)


@router.post("/users/{uid}/delegation", dependencies=csrf)
def user_delegation(
    uid: int,
    request: Request,
    delegate_id: str = Form(""),
    until: str = Form(""),  # type: ignore[no-untyped-def]
    user: User = Depends(admin_user),
    db: Session = Depends(get_db),
):
    target = db.get(User, uid)
    if target is None:
        raise HTTPException(status_code=404)
    errors: list[str] = []
    d = db.get(User, opt_int(delegate_id)) if opt_int(delegate_id) else None
    until_d = parse_date(until, "Until", errors)
    if errors:
        flash(request, " ".join(errors), "error")
        return redirect("/admin/users")
    try:
        moved = wf.set_delegation(db, target, d, until_d, user)
        db.commit()
        flash(request, f"Delegation saved for {target.display_name}; {moved} waiting approval(s) moved.", "success")
    except wf.WorkflowError as e:
        db.rollback()
        flash(request, str(e), "error")
    return redirect("/admin/users")
