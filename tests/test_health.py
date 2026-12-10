"""Deep health checks: /health/deep, Admin > Status, and `cli health`."""

from __future__ import annotations

from collections import namedtuple
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from app import health
from app.config import get_settings
from app.models import OutboxMessage
from tests.conftest import login


@pytest.fixture()
def migrated(db):
    """The test schema is built from the models; give it the version row a migrated database has."""
    db.execute(text("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL)"))
    db.execute(text("DELETE FROM alembic_version"))
    db.execute(text("INSERT INTO alembic_version (version_num) VALUES (:v)"), {"v": health._migration_head()})
    db.commit()
    return db


def queue(db, minutes_old=0, attempts=0):
    db.add(
        OutboxMessage(
            to_addr="a@example.com",
            subject="s",
            body="b",
            attempts=attempts,
            created_at=datetime.now(UTC) - timedelta(minutes=minutes_old),
        )
    )
    db.commit()


def test_healthy(client, migrated):
    r = client.get("/health/deep")
    assert r.status_code == 200 and r.json() == {
        "status": "ok",
        "checks": {"database": "ok", "mail": "ok", "uploads": "ok"},
    }


def test_the_public_endpoint_shows_no_details(client, migrated, monkeypatch):
    queue(migrated, minutes_old=120)
    body = client.get("/health/deep").text
    for secret in ("queued", "minutes", "/data", "uploads/", "migration", "docker", str(get_settings().upload_dir)):
        assert secret not in body, secret


def test_database_at_the_wrong_migration_is_unhealthy(client, migrated):
    migrated.execute(text("UPDATE alembic_version SET version_num = '0001'"))
    migrated.commit()
    r = client.get("/health/deep")
    assert r.status_code == 503 and r.json()["checks"]["database"] == "fail"
    assert r.json()["checks"]["mail"] == "fail", "later checks are skipped, not reported healthy"


def test_missing_migrations_table_is_unhealthy(client, db):
    db.execute(text("DROP TABLE IF EXISTS alembic_version"))
    db.commit()
    assert client.get("/health/deep").status_code == 503


def test_unreachable_database(db, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(db, "execute", boom)
    c = health.check_database(db)
    assert not c.ok and "Cannot query" in c.detail and "connection refused" not in c.detail


def test_stuck_mail_queue_is_unhealthy_but_a_fresh_queue_is_fine(client, migrated):
    queue(migrated, minutes_old=2)
    assert client.get("/health/deep").status_code == 200
    queue(migrated, minutes_old=45)
    r = client.get("/health/deep")
    assert r.status_code == 503 and r.json()["checks"]["mail"] == "fail"
    c = health.check_mail(migrated)
    assert "45 minutes" in c.detail or ("44 minutes" in c.detail and "mail sender" in c.detail)


def test_permanently_failed_mail_is_a_warning_not_an_outage(migrated):
    queue(migrated, minutes_old=600, attempts=5)  # given up on: not "waiting"
    c = health.check_mail(migrated)
    assert c.ok and c.warn and "1 failed permanently" in c.detail


def test_upload_volume_problems(monkeypatch, tmp_path):
    s = get_settings()
    blocked = tmp_path / "afile"
    blocked.write_text("x")
    monkeypatch.setattr(s, "upload_dir", blocked / "sub")  # a path under a file can't be created
    c = health.check_uploads()
    assert not c.ok and "not writable" in c.detail

    monkeypatch.setattr(s, "upload_dir", tmp_path / "uploads")
    assert health.check_uploads().ok
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(health.shutil, "disk_usage", lambda p: usage(100 * 1024**3, 99 * 1024**3, 1 * 1024**3))
    c = health.check_uploads()
    assert not c.ok and "1,024" not in c.detail and "1024 MB" in c.detail and "1%" in c.detail
    monkeypatch.setattr(health.shutil, "disk_usage", lambda p: usage(1000 * 1024**3, 0, 100 * 1024**3))
    assert health.check_uploads().ok


def test_admin_status_page(client, migrated, users):
    login(client, users["requestor"])
    assert client.get("/admin/status").status_code == 403
    login(client, users["buyer"])
    page = client.get("/admin/status").text
    assert "System status" in page and "healthy" in page and "Reachable, migrations current" in page
    queue(migrated, minutes_old=90)
    assert "needs attention" in client.get("/admin/status").text


def test_cli_health_exit_codes(migrated, monkeypatch, capsys):
    from app import cli

    monkeypatch.setattr(cli, "SessionLocal", lambda: migrated)
    monkeypatch.setattr(migrated, "close", lambda: None)
    assert cli.main(["health"]) == 0
    assert "OK   database" in capsys.readouterr().out
    queue(migrated, minutes_old=90)
    assert cli.main(["health"]) == 1
    out = capsys.readouterr().out
    assert "FAIL mail" in out
    assert cli.main(["health", "--only", "database,uploads"]) == 0, "a subset ignores the failing check"
