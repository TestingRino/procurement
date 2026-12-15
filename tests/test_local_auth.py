"""Local email + password sign-in (PT_LOCAL_AUTH): staging, or production with PT_REQUIRE_ENTRA=false;
alongside optional Entra SSO."""

from __future__ import annotations

import logging
import re

import pytest
from sqlalchemy import select

from app.config import Settings
from app.models import AuditEvent, User
from app.passwords import hash_password, password_problems, verify_password

SECRET = "s" * 48
# Built at runtime so no scanner mistakes test values for real credentials.
ADMIN_PW = "-".join(["harbor", "lantern", "quiet", "river"])
USER_PW = "-".join(["riley", "temporary", "phrase"])
NEW_PW = "-".join(["riley", "chosen", "phrase", "2"])


def csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def test_hashing():
    h = hash_password(USER_PW)
    assert h.startswith("scrypt$") and USER_PW not in h
    assert verify_password(USER_PW, h) and not verify_password(NEW_PW, h)
    assert not verify_password(USER_PW, None) and not verify_password(USER_PW, "garbage")
    assert hash_password(USER_PW) != h, "salted"
    assert password_problems("short") and password_problems("aaaaaaaaaaaaaa")
    assert password_problems("riley-is-my-password", "riley@example.com")
    assert not password_problems(NEW_PW, "someone@example.com")


def test_production_refuses_local_auth():
    with pytest.raises(ValueError, match="PT_LOCAL_AUTH"):
        Settings(
            env="production",
            local_auth=True,
            session_secret=SECRET,
            base_url="https://x",
            database_url="postgresql://x",
            oidc_authority="https://login.microsoftonline.us/t/v2.0",
            oidc_client_id="i",
            oidc_client_secret="s",
        )


PRODUCTION = {
    "env": "production",
    "auth_mode": "oidc",
    "session_secret": SECRET,
    "base_url": "https://x",
    "database_url": "postgresql://x",
}
ENTRA = {"oidc_authority": "https://login.microsoftonline.us/t/v2.0", "oidc_client_id": "i", "oidc_client_secret": "s"}


def test_REQ_040_production_signs_in_with_local_accounts_when_entra_is_not_required(monkeypatch, caplog):
    """Requirement REQ-040: PT_REQUIRE_ENTRA=false in the server's settings lets production run on local
    accounts with no Entra settings, and every start logs that it does."""
    monkeypatch.setenv("PT_REQUIRE_ENTRA", "false")
    with caplog.at_level(logging.WARNING, logger="procurement.config"):
        s = Settings(**PRODUCTION, local_auth=True)
    assert s.local_auth and not s.oidc_configured and s.auth_mode == "oidc"
    assert "PT_REQUIRE_ENTRA=false" in caplog.text


def test_REQ_040_production_signs_in_with_entra_or_local_accounts_never_both():
    """With both on, an admin could give an Entra user's account a local password and sign in as them
    without Entra's multi-factor sign-in."""
    with pytest.raises(ValueError, match="remove the Entra settings"):
        Settings(**PRODUCTION, **ENTRA, require_entra=False, local_auth=True)


def test_REQ_040_without_entra_production_still_needs_local_accounts():
    with pytest.raises(ValueError, match="PT_LOCAL_AUTH=true"):
        Settings(**PRODUCTION, require_entra=False)


def test_REQ_040_by_default_production_requires_entra_and_refuses_local_accounts():
    Settings(**PRODUCTION, **ENTRA)
    with pytest.raises(ValueError, match="PT_OIDC_AUTHORITY"):
        Settings(**PRODUCTION)
    with pytest.raises(ValueError, match="PT_REQUIRE_ENTRA=false"):
        Settings(**PRODUCTION, **ENTRA, local_auth=True)


@pytest.mark.parametrize(
    ("unsafe", "named"),
    [
        ({"base_url": "http://x"}, "PT_BASE_URL"),
        ({"database_url": "sqlite:///x"}, "PostgreSQL"),
        ({"sam_demo": True}, "PT_SAM_DEMO"),
    ],
)
def test_REQ_040_the_switch_relaxes_no_other_production_rule(unsafe, named):
    with pytest.raises(ValueError, match=named):
        Settings(**{**PRODUCTION, **unsafe}, require_entra=False, local_auth=True)


@pytest.fixture()
def local_client(db, monkeypatch):
    from fastapi.testclient import TestClient

    from app.config import get_settings
    from app.main import create_app

    monkeypatch.delenv("PT_AUTH_MODE", raising=False)
    for k, v in {
        "PT_ENV": "staging",
        "PT_SESSION_SECRET": SECRET,
        "PT_LOCAL_AUTH": "true",
        "PT_LOCAL_ADMIN_EMAIL": "staging-admin@example.com",
        "PT_LOCAL_ADMIN_PASSWORD": ADMIN_PW,
    }.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    with TestClient(create_app(), base_url="https://testserver") as c:
        yield c
    get_settings.cache_clear()


def bootstrap(db, monkeypatch):
    from app import cli

    monkeypatch.setattr(cli, "SessionLocal", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)
    assert cli.main(["bootstrap-local-admin"]) == 0


def sign_in(client, email, password):
    page = client.get("/login")
    return client.post(
        "/login", data={"csrf_token": csrf(page.text), "email": email, "password": password}, follow_redirects=False
    )


def test_bootstrap_admin_and_sign_in(local_client, db, monkeypatch):
    bootstrap(db, monkeypatch)
    admin = db.scalar(select(User).where(User.email == "staging-admin@example.com"))
    assert admin.is_admin and admin.password_hash and ADMIN_PW not in admin.password_hash
    bootstrap(db, monkeypatch)  # idempotent
    page = local_client.get("/login")
    assert page.status_code == 200 and "Sign in with Microsoft" not in page.text  # SSO not configured
    assert local_client.get("/login/microsoft").status_code == 404
    r = sign_in(local_client, "Staging-Admin@example.com", ADMIN_PW)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert local_client.get("/admin").status_code == 200
    assert not any(ADMIN_PW in str(e.details) + e.summary for e in db.scalars(select(AuditEvent)))


def test_wrong_password_is_generic_and_locks(local_client, db, users, monkeypatch):
    bootstrap(db, monkeypatch)
    for _ in range(5):
        r = sign_in(local_client, "staging-admin@example.com", "wrong-password-xyz")
        assert r.status_code == 401 and "incorrect" in r.text
    r = sign_in(local_client, "staging-admin@example.com", ADMIN_PW)
    assert r.status_code == 401, "locked even with the right password"
    unknown = sign_in(local_client, "nobody@example.com", ADMIN_PW)
    assert unknown.status_code == 401 and unknown.text.count("incorrect") == r.text.count("incorrect")


def test_admin_gives_temporary_password_and_user_must_change(local_client, db, users, monkeypatch):
    bootstrap(db, monkeypatch)
    sign_in(local_client, "staging-admin@example.com", ADMIN_PW)
    token = csrf(local_client.get("/admin/users").text)
    riley = users["requestor"]
    # Roles for a local account can be set here (before the same admin sets its password: an admin may not
    # grant roles to an account whose password they set, REQ-006).
    local_client.post(
        "/admin/users",
        data={
            "csrf_token": token,
            "id": riley.id,
            "display_name": riley.display_name,
            "is_active": "on",
            "role_finance_admin": "on",
        },
    )
    local_client.post(f"/admin/users/{riley.id}/password", data={"csrf_token": token, "password": USER_PW})
    db.expire_all()
    assert db.get(User, riley.id).must_change_password and db.get(User, riley.id).roles == "finance_admin"
    local_client.post("/logout", data={"csrf_token": token})
    r = sign_in(local_client, riley.email, USER_PW)
    assert r.headers["location"] == "/me/password"
    assert local_client.get("/", follow_redirects=False).headers["location"] == "/me/password"
    page = local_client.get("/me/password")
    r = local_client.post(
        "/me/password",
        data={"csrf_token": csrf(page.text), "current": USER_PW, "new": NEW_PW, "confirm": NEW_PW},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert local_client.get("/", follow_redirects=False).status_code == 200


def test_admin_cannot_change_own_roles_or_sso_roles(local_client, db, users, monkeypatch):
    bootstrap(db, monkeypatch)
    sign_in(local_client, "staging-admin@example.com", ADMIN_PW)
    admin = db.scalar(select(User).where(User.email == "staging-admin@example.com"))
    sso = users["finance"]
    sso.oid = "entra-object-id"
    db.commit()
    token = csrf(local_client.get("/admin/users").text)
    local_client.post(
        "/admin/users", data={"csrf_token": token, "id": admin.id, "display_name": "x", "is_active": "on"}
    )
    local_client.post("/admin/users", data={"csrf_token": token, "id": sso.id, "display_name": "y", "is_active": "on"})
    db.expire_all()
    assert db.get(User, admin.id).roles == "procurement_admin,finance_admin"
    assert db.get(User, sso.id).roles == "finance_admin"


def test_sso_button_when_entra_configured(local_client, monkeypatch):
    from app.config import get_settings

    for k, v in {
        "PT_OIDC_AUTHORITY": "https://login.microsoftonline.us/t/v2.0",
        "PT_OIDC_CLIENT_ID": "id",
        "PT_OIDC_CLIENT_SECRET": "x",
    }.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    assert "Sign in with Microsoft" in local_client.get("/login").text


def test_dev_mode_unchanged(client):
    assert client.get("/login", follow_redirects=False).headers["location"] == "/dev-login"
    assert client.post("/login", data={}).status_code in (403, 404)
