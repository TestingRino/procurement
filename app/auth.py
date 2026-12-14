"""Sign-in: Microsoft Entra ID (OIDC), local email + password accounts (PT_LOCAL_AUTH: development
and staging, or production with PT_REQUIRE_ENTRA=false), and a development-only pick-a-user login.

For Entra users, admin roles come from Entra app roles in the ID token ("roles" claim), so who is
an admin is managed in Entra (Enterprise applications → Users and groups), not in this app.
Local accounts get their roles from the Users page instead. Everyone in
the tenant who is assigned to the app can submit requests.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import get_db
from app.models import User
from app.passwords import hash_password, password_problems, verify_password
from app.security import verify_csrf

router = APIRouter()
log = logging.getLogger("procurement.auth")
_oauth = None


def oauth_client():  # type: ignore[no-untyped-def]
    global _oauth
    if _oauth is None:
        from authlib.integrations.starlette_client import OAuth

        s = get_settings()
        _oauth = OAuth()
        _oauth.register(
            name="entra",
            client_id=s.oidc_client_id,
            client_secret=s.oidc_client_secret,
            server_metadata_url=s.oidc_authority.rstrip("/") + "/.well-known/openid-configuration",
            client_kwargs={"scope": "openid profile email"},
        )
    return _oauth.entra


def map_roles(token_roles: list[str], s: Settings) -> str:
    roles = []
    if s.role_procurement_admin in token_roles:
        roles.append("procurement_admin")
    if s.role_finance_admin in token_roles:
        roles.append("finance_admin")
    return ",".join(roles)


def check_tenant(claims: dict, s: Settings) -> None:
    """Accept a token only from the tenant this deployment is configured for (REQ-009)."""
    tid = str(claims.get("tid") or "").lower()
    if not s.oidc_tenant_id or tid != s.oidc_tenant_id:
        log.warning("sign-in refused: token tenant %r is not the configured tenant", tid)
        raise HTTPException(status_code=403, detail="Your account is not in this organization's Microsoft tenant.")


def upsert_user(db: Session, oid: str, email: str, name: str, roles: str) -> User:
    """Find the person by their Entra object id; the first sign-in of a pre-created account links it by
    email (audited). Later sign-ins never change who an account is: the email only follows the tenant
    when no other account already has it."""
    from app.workflow import audit

    email = email.strip().lower()
    user = db.scalar(select(User).where(User.oid == oid))
    if user is None:
        # An admin may have pre-created this person (e.g. as a project lead) by email.
        user = db.scalar(select(User).where(func.lower(User.email) == email, User.oid.is_(None)))
        if user is not None:
            audit(
                db, None, user, "account_linked", f"Pre-created account {user.email} linked to Entra id {oid}", oid=oid
            )
    if user is None:
        if db.scalar(select(User.id).where(func.lower(User.email) == email)):
            log.warning("sign-in refused: %r already belongs to an account with a different Entra id", email)
            raise HTTPException(status_code=403, detail="This email already belongs to a different account.")
        user = User(oid=oid, email=email, display_name=name or email)
        db.add(user)
    elif user.email != email:
        taken = db.scalar(select(User.id).where(func.lower(User.email) == email, User.id != user.id))
        if taken is None:
            audit(db, None, user, "email_changed", f"Email changed from {user.email} to {email} (from Entra)")
            user.email = email
        else:
            log.warning("sign-in email for account %s matches another account; email left unchanged", user.id)
    user.oid = oid
    user.display_name = name or user.display_name
    user.roles = roles
    user.last_login_at = datetime.now(UTC)
    db.commit()
    return user


class LoginRequiredError(Exception):
    pass


class PasswordChangeRequiredError(Exception):
    pass


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    uid = request.session.get("uid")
    user = db.get(User, uid) if uid else None
    if user is None or not user.is_active:
        request.session.pop("uid", None)
        raise LoginRequiredError()
    # A temporary password set by an admin must be replaced before anything else.
    if user.must_change_password and request.url.path not in ("/me/password", "/logout"):
        raise PasswordChangeRequiredError()
    return user


def admin_user(user: User = Depends(current_user)) -> User:
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Admins only (Procurement or Finance).")
    return user


@router.get("/login")
async def login(request: Request):  # type: ignore[no-untyped-def]
    """Choose a sign-in method: straight to Entra when it is the only one, otherwise a page with
    'Sign in with Microsoft' (if configured) and the local email + password form (if enabled)."""
    s = get_settings()
    if s.auth_mode == "dev":
        return RedirectResponse("/dev-login", status_code=303)
    if s.local_auth:
        from app.web.common import render

        return render(request, "login.html", user=None, sso=s.oidc_configured, error="")
    if not s.oidc_configured:
        # Nothing configured yet: fail closed, nobody can sign in.
        raise HTTPException(
            status_code=503,
            detail="Sign-in isn't configured on this deployment yet. "
            "An administrator needs to add the Entra ID settings or turn on local accounts.",
        )
    return await oauth_client().authorize_redirect(request, s.base_url.rstrip("/") + "/auth/callback")


@router.get("/login/microsoft")
async def login_microsoft(request: Request):  # type: ignore[no-untyped-def]
    s = get_settings()
    if s.auth_mode == "dev" or not s.oidc_configured:
        raise HTTPException(status_code=404)
    return await oauth_client().authorize_redirect(request, s.base_url.rstrip("/") + "/auth/callback")


def _utc(d: datetime | None) -> datetime | None:
    return d.replace(tzinfo=UTC) if d is not None and d.tzinfo is None else d


@router.post("/login", dependencies=[Depends(verify_csrf)])
async def login_local(request: Request, db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    """Local email + password sign-in. One message for every failure, so it never reveals which
    accounts exist; an account locks for a while after repeated wrong passwords."""
    from app.web.common import render
    from app.workflow import audit

    s = get_settings()
    if not s.local_auth or s.auth_mode == "dev":
        raise HTTPException(status_code=404)
    form = await request.form()
    email = str(form.get("email", "")).strip().lower()[:255]
    password = str(form.get("password", ""))[:1024]
    user = db.scalar(select(User).where(func.lower(User.email) == email)) if email else None
    now = datetime.now(UTC)
    locked = user is not None and _utc(user.locked_until) is not None and _utc(user.locked_until) > now
    ok = verify_password(password, user.password_hash if user else None)
    if user is None or locked or not ok or not user.is_active:
        # Failed sign-ins go to the application log (for the SIEM); never the password, and the address
        # is quoted so a crafted value can't forge log lines.
        why = (
            "unknown account"
            if user is None
            else "account locked"
            if locked
            else "inactive account"
            if ok and not user.is_active
            else "wrong password"
        )
        log.warning(
            "failed sign-in for %r from %s: %s", email[:100], request.client.host if request.client else "?", why
        )
        if user is not None and not locked and not ok:
            user.failed_logins += 1
            if user.failed_logins >= s.login_max_failures:
                user.locked_until = now + timedelta(minutes=s.login_lockout_minutes)
                user.failed_logins = 0
                audit(
                    db,
                    None,
                    None,
                    "login_locked",
                    f"{user.email} locked for {s.login_lockout_minutes} minutes after repeated wrong passwords",
                )
            db.commit()
        msg = "Email or password is incorrect, or the account is locked. Try again in a few minutes, or ask an admin."
        return render(request, "login.html", 401, user=None, sso=s.oidc_configured, error=msg, email=email)
    user.failed_logins = 0
    user.locked_until = None
    user.last_login_at = now
    audit(db, None, user, "login", f"{user.email} signed in with a local account")
    db.commit()
    request.session.clear()
    request.session["uid"] = user.id
    return RedirectResponse("/me/password" if user.must_change_password else "/", status_code=303)


def set_local_password(db: Session, user: User, password: str, *, actor: User | None, temporary: bool) -> list[str]:
    """Set a local password (admin reset = temporary, user must change it at next sign-in)."""
    from app.workflow import audit

    problems = password_problems(password, user.email)
    if problems:
        return problems
    user.password_hash = hash_password(password)
    user.must_change_password = temporary
    user.failed_logins = 0
    user.locked_until = None
    who = "by an admin (temporary)" if temporary else "by the user"
    audit(
        db,
        None,
        actor,
        "password_set",
        f"Local password for {user.email} set {who}",
        target_user_id=user.id,  # the account, by id: email can change (REQ-006)
    )
    return []


@router.get("/auth/callback")
async def auth_callback(request: Request, db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    s = get_settings()
    if not s.oidc_configured:
        raise HTTPException(status_code=503, detail="Sign-in isn't configured on this deployment yet.")
    token = await oauth_client().authorize_access_token(request)
    claims = token.get("userinfo") or {}
    oid = claims.get("oid")
    email = claims.get("preferred_username") or claims.get("email") or ""
    check_tenant(claims, s)
    if not oid or not email:
        raise HTTPException(status_code=400, detail="Sign-in token is missing oid/email claims.")
    user = upsert_user(db, oid, email, claims.get("name", ""), map_roles(claims.get("roles", []), s))
    if not user.is_active:
        log.warning("sign-in refused for disabled account %r", user.email)
        raise HTTPException(status_code=403, detail="Your account is disabled in the procurement tracker.")
    from app.workflow import audit

    audit(db, None, user, "login", f"{user.email} signed in with Microsoft")
    db.commit()
    request.session.clear()
    request.session["uid"] = user.id
    return RedirectResponse("/", status_code=303)


@router.post("/logout", dependencies=[Depends(verify_csrf)])
async def logout(request: Request):  # type: ignore[no-untyped-def]
    request.session.clear()
    return RedirectResponse("/signed-out", status_code=303)


# ----- development login: lists users and lets you become one. Never enabled in production.


@router.get("/dev-login")
def dev_login_page(request: Request, db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    if get_settings().auth_mode != "dev":
        raise HTTPException(status_code=404)
    from app.web.common import render

    users = db.scalars(select(User).order_by(User.display_name)).all()
    return render(request, "dev_login.html", users=users, user=None)


@router.post("/dev-login", dependencies=[Depends(verify_csrf)])
async def dev_login(request: Request, db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    if get_settings().auth_mode != "dev":
        raise HTTPException(status_code=404)
    form = await request.form()
    user = db.get(User, int(str(form.get("user_id", "0"))))
    if user is None:
        raise HTTPException(status_code=400, detail="Pick a user.")
    request.session.clear()
    request.session["uid"] = user.id
    return RedirectResponse("/", status_code=303)
