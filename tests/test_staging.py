"""Staging mode (smoke-landing on Cloud Run): never the dev login, starts without optional secrets,
and fails closed when sign-in isn't configured."""

from __future__ import annotations

import logging

import pytest

from app.config import Settings
from app.models import User

GOOD_SECRET = "x" * 48


def test_staging_refuses_dev_login():
    with pytest.raises(ValueError, match="dev login"):
        Settings(env="staging", auth_mode="dev", session_secret=GOOD_SECRET)


def test_staging_needs_a_real_session_secret():
    with pytest.raises(ValueError, match="PT_SESSION_SECRET"):
        Settings(env="staging", auth_mode="oidc", session_secret="short")


def test_staging_starts_without_oidc_or_database_and_warns(caplog):
    with caplog.at_level(logging.WARNING, logger="procurement.config"):
        s = Settings(
            env="staging",
            auth_mode="oidc",
            session_secret=GOOD_SECRET,
            database_url="sqlite:////tmp/x.db",
            base_url="http://localhost:8080",
        )
    assert not s.oidc_configured and s.secure_cookies
    assert "No sign-in method is configured" in caplog.text and "PT_BASE_URL" in caplog.text


def test_production_rules_unchanged():
    with pytest.raises(ValueError, match="PostgreSQL"):
        Settings(
            env="production",
            auth_mode="oidc",
            session_secret=GOOD_SECRET,
            base_url="https://x",
            oidc_authority="https://login.microsoftonline.us/t/v2.0",
            oidc_client_id="id",
            oidc_client_secret="s",
            database_url="sqlite:///x.db",
        )


@pytest.fixture()
def staging_client(db, monkeypatch):
    from fastapi.testclient import TestClient

    from app.config import get_settings
    from app.main import create_app

    monkeypatch.setenv("PT_ENV", "staging")
    monkeypatch.setenv("PT_AUTH_MODE", "oidc")
    monkeypatch.setenv("PT_SESSION_SECRET", GOOD_SECRET)
    get_settings.cache_clear()
    with TestClient(create_app(), base_url="https://testserver") as c:
        yield c
    get_settings.cache_clear()


def test_staging_health_and_fail_closed_login(staging_client):
    assert staging_client.get("/healthz").json() == {"status": "ok"}
    assert staging_client.get("/health").json() == {"status": "ok"}  # Cloud Run reserves /healthz
    r = staging_client.get("/login", follow_redirects=False)
    assert r.status_code == 503 and "configured on this deployment" in r.text
    assert staging_client.get("/dev-login").status_code == 404
    assert "Strict-Transport-Security" in staging_client.get("/healthz").headers


def test_set_buyer_never_redirects_offsite(client, db, users):
    from app import workflow as wf
    from tests.conftest import login
    from tests.test_lifecycle import approve_all, make_request

    req = make_request(db, users["requestor"])
    wf.submit(db, req, users["requestor"])
    approve_all(db, req, users)
    db.commit()
    csrf = login(client, users["buyer"])
    r = client.post(
        f"/admin/requests/{req.id}/buyer",
        data={"csrf_token": csrf, "buyer_id": "me"},
        headers={"referer": "https://evil.example/phish"},
        follow_redirects=False,
    )
    assert r.headers["location"] == f"/requests/{req.id}"


def test_auth_mode_defaults_to_oidc_outside_development(monkeypatch):
    monkeypatch.delenv("PT_AUTH_MODE", raising=False)  # conftest sets dev for the other tests
    assert Settings(env="staging", session_secret=GOOD_SECRET).auth_mode == "oidc"
    assert Settings(env="development").auth_mode == "dev"


def test_demo_data_loads_once_and_shows(client, db):
    from app.demo_data import create_demo_requests
    from app.models import Attachment, PurchaseRequest, RequestStatus
    from tests.conftest import login

    assert "created" in create_demo_requests(db)[0]
    assert create_demo_requests(db) == ["demo requests already present"]
    reqs = db.query(PurchaseRequest).all()
    statuses = {r.status for r in reqs}
    assert {RequestStatus.DRAFT, RequestStatus.IN_APPROVAL, RequestStatus.ORDERED, RequestStatus.CLOSED} <= statuses
    photo = db.query(Attachment).filter(Attachment.category == "Photo").first()
    buyer = db.query(User).filter(User.email == "buyer@example.com").one()
    login(client, buyer)
    for r in reqs:
        assert client.get(f"/requests/{r.id}").status_code == 200
    assert client.get(f"/requests/{photo.request_id}/files/{photo.id}/image").headers["content-type"] == "image/png"
    assert client.get("/admin/reports").status_code == 200


def test_demo_data_refused_in_production(monkeypatch):
    from app import cli

    monkeypatch.setattr(
        cli, "get_settings", lambda: Settings(env="development").model_copy(update={"env": "production"})
    )
    assert cli.main(["demo-data"]) == 2


def test_REQ_015_staging_and_production_name_the_business_timezone(monkeypatch):
    """Requirement REQ-015: outside development the deployment must say which timezone business dates are in;
    development defaults to the organization's zone."""
    monkeypatch.delenv("PT_TIMEZONE", raising=False)
    with pytest.raises(ValueError, match="PT_TIMEZONE is required"):
        Settings(env="staging", auth_mode="oidc", session_secret=GOOD_SECRET)
    with pytest.raises(ValueError, match="not a timezone"):
        Settings(env="staging", auth_mode="oidc", session_secret=GOOD_SECRET, timezone="Central")
    assert Settings(env="staging", auth_mode="oidc", session_secret=GOOD_SECRET, timezone="America/Chicago")
    assert Settings(env="development").timezone == "America/Chicago"
