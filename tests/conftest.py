from __future__ import annotations

import os
import re
from collections.abc import Iterator

import pytest

os.environ.setdefault("PT_ENV", "test")
os.environ.setdefault("PT_AUTH_MODE", "dev")


@pytest.fixture(autouse=True)
def _business_timezone(monkeypatch) -> None:
    """Every deployment names the zone business dates are in (REQ-015: compose, .smoke.yml, CI), so the
    staging and production settings these tests build do too. The tests of that requirement remove it."""
    monkeypatch.setenv("PT_TIMEZONE", "America/Chicago")


@pytest.fixture()
def db(tmp_path, monkeypatch) -> Iterator:
    monkeypatch.setenv("PT_UPLOAD_DIR", str(tmp_path / "uploads"))
    from app.config import get_settings

    get_settings.cache_clear()
    from app import db as dbmod
    from app.db import Base
    from app.demo import create_demo_users
    from app.seed import seed

    # SQLite by default. Set PT_TEST_DATABASE_URL to a PostgreSQL URL to run the same tests against
    # production's database engine (CI does); the schema is dropped and rebuilt for every test.
    url = os.environ.get("PT_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'test.db'}"
    engine = dbmod.init_engine(url)
    import app.models  # noqa: F401  (register tables)

    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    install_audit_guard(engine)  # the same append-only triggers migration 0007 installs in production
    s = dbmod.SessionLocal()
    seed(s)
    create_demo_users(s)
    yield s
    s.rollback()  # some tests replace s.close() with a no-op; ending the transaction frees its locks anyway
    s.close()
    if not url.startswith("sqlite"):
        engine.dispose()
    get_settings.cache_clear()


def audit_guard_migration():
    """Load migration 0007 by path (migrations aren't a package) to reuse its frozen trigger SQL."""
    import importlib.util
    from pathlib import Path

    path = next(
        (Path(__file__).resolve().parents[1] / "migrations" / "versions").glob("*_0007_protect_audit_history.py")
    )
    spec = importlib.util.spec_from_file_location("migration_0007", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def install_audit_guard(engine) -> None:
    from sqlalchemy import text

    m = audit_guard_migration()
    statements = {"postgresql": m.POSTGRES_UP, "sqlite": m.SQLITE_UP}[engine.dialect.name]
    with engine.begin() as conn:
        for stmt in statements:
            conn.execute(text(stmt))


def using_postgres() -> bool:
    return bool(os.environ.get("PT_TEST_DATABASE_URL", "").startswith("postgresql"))


requires_postgres = pytest.mark.skipif(
    not using_postgres(), reason="needs PT_TEST_DATABASE_URL=postgresql+psycopg://..."
)


@pytest.fixture()
def users(db):
    from sqlalchemy import select

    from app.models import User

    return {u.email.split("@")[0]: u for u in db.scalars(select(User)).all()}


@pytest.fixture()
def client(db):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as c:
        yield c


def csrf_of(html: str) -> str:
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert m, "no csrf token in page"
    return m.group(1)


def login(client, user) -> str:
    page = client.get("/dev-login")
    token = csrf_of(page.text)
    r = client.post("/dev-login", data={"user_id": user.id, "csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303
    return csrf_of(client.get("/").text)
