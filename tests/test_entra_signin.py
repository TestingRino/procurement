"""Entra sign-in: the tenant is checked, and an account is linked once, by email, and audited."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app import auth
from app.config import get_settings
from app.models import AuditEvent, User

TENANT = "11111111-2222-3333-4444-555555555555"


@pytest.fixture()
def entra(db, monkeypatch):
    """Entra configured for TENANT; the token exchange is replaced by whatever claims the test sets."""
    monkeypatch.setenv("PT_OIDC_AUTHORITY", f"https://login.example.com/{TENANT}/v2.0")
    monkeypatch.setenv("PT_OIDC_CLIENT_ID", "client")
    monkeypatch.setenv("PT_OIDC_CLIENT_SECRET", "not-a-real-secret")
    get_settings.cache_clear()
    claims: dict = {}

    class Stub:
        async def authorize_access_token(self, request):
            return {"userinfo": claims}

    monkeypatch.setattr(auth, "oauth_client", lambda: Stub())
    yield claims
    get_settings.cache_clear()


def good_claims(**over):
    return {
        "oid": "oid-new",
        "preferred_username": "new.person@example.com",
        "name": "New Person",
        "tid": TENANT,
        **over,
    }


def test_REQ_009_tenant_id_is_read_from_the_authority(monkeypatch):
    """Requirement REQ-009: the configured tenant comes from the authority URL; a multi-tenant authority names none."""
    assert get_settings().oidc_tenant_id == "" or get_settings().oidc_tenant_id
    monkeypatch.setenv("PT_OIDC_AUTHORITY", f"https://login.example.com/{TENANT.upper()}/v2.0")
    get_settings.cache_clear()
    assert get_settings().oidc_tenant_id == TENANT
    monkeypatch.setenv("PT_OIDC_AUTHORITY", "https://login.example.com/common/v2.0")
    get_settings.cache_clear()
    assert get_settings().oidc_tenant_id == ""
    get_settings.cache_clear()


@pytest.mark.parametrize("tid", ["99999999-2222-3333-4444-555555555555", "", None])
def test_REQ_009_token_from_another_tenant_is_refused(client, db, entra, tid):
    """Requirement REQ-009: a token whose tid is not the configured tenant (or has none) creates no session or user."""
    entra.update(good_claims(tid=tid))
    r = client.get("/auth/callback", follow_redirects=False)
    assert r.status_code == 403
    assert db.scalar(select(User).where(User.oid == "oid-new")) is None


def test_REQ_009_multi_tenant_authority_accepts_nobody(client, db, entra, monkeypatch):
    """Requirement REQ-009: with no tenant in the authority URL every token is refused (fails closed)."""
    monkeypatch.setenv("PT_OIDC_AUTHORITY", "https://login.example.com/common/v2.0")
    get_settings.cache_clear()
    entra.update(good_claims())
    assert client.get("/auth/callback", follow_redirects=False).status_code == 403


def test_REQ_009_token_from_the_configured_tenant_signs_in(client, db, entra):
    """Requirement REQ-009: the same flow works for the configured tenant."""
    entra.update(good_claims())
    r = client.get("/auth/callback", follow_redirects=False)
    assert r.status_code == 303
    assert db.scalar(select(User).where(User.oid == "oid-new")) is not None


def test_REQ_009_first_sign_in_links_a_pre_created_account_and_audits_it(db):
    """Requirement REQ-009: the link to a pre-created account (no oid yet) is recorded in the audit trail."""
    db.add(User(email="lead@example.com", display_name="Lead"))
    db.commit()
    u = auth.upsert_user(db, "oid-lead", "Lead@Example.com", "Lead", "")
    assert u.oid == "oid-lead"
    event = db.scalar(select(AuditEvent).where(AuditEvent.action == "account_linked"))
    assert event is not None and event.actor_id == u.id and event.details["oid"] == "oid-lead"


def test_REQ_009_an_account_that_already_has_an_oid_is_not_linked_by_email(db):
    """Requirement REQ-009: a second Entra identity with the same email is refused, and the first account is untouched."""
    first = auth.upsert_user(db, "oid-1", "same@example.com", "One", "finance_admin")
    with pytest.raises(HTTPException) as refused:
        auth.upsert_user(db, "oid-2", "same@example.com", "Two", "")
    assert refused.value.status_code == 403
    db.refresh(first)
    assert first.oid == "oid-1"
    assert first.roles == "finance_admin" and first.email == "same@example.com"


def test_REQ_009_later_sign_in_cannot_take_another_accounts_email(db):
    """Requirement REQ-009: a changed email claim is applied (audited) only when no other account has it."""
    a = auth.upsert_user(db, "oid-a", "a@example.com", "A", "")
    b = auth.upsert_user(db, "oid-b", "b@example.com", "B", "")
    auth.upsert_user(db, "oid-a", "b@example.com", "A", "")  # A now claims B's address
    db.refresh(a)
    db.refresh(b)
    assert a.email == "a@example.com" and b.email == "b@example.com"
    auth.upsert_user(db, "oid-a", "a.renamed@example.com", "A", "")
    db.refresh(a)
    assert a.email == "a.renamed@example.com"
    assert db.scalar(select(AuditEvent).where(AuditEvent.action == "email_changed")) is not None
