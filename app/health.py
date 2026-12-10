"""Deep health checks: is the app actually able to do its job, not just answer HTTP?

`/healthz` (shallow) only proves the web process is up. These checks prove the things that fail
quietly in practice: the database is reachable and migrated, queued email is actually leaving, and the
upload volume is writable and not full. They back three things:
- `GET /health/deep`: unauthenticated, names and pass/fail only (no paths, versions or counts);
- Admin > Status: the same checks with the details an administrator needs;
- `python -m app.cli health`: exit code 0/1 for container health checks and cron monitors.
"""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.mailer import MAX_ATTEMPTS
from app.models import OutboxMessage


@dataclass
class Check:
    name: str
    ok: bool
    detail: str  # for administrators; never exposed on the unauthenticated endpoint
    warn: bool = False  # passing, but worth looking at


def _migration_head() -> str:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parent.parent / "migrations"))
    return ScriptDirectory.from_config(cfg).get_current_head() or ""


def check_database(db: Session) -> Check:
    try:
        db.execute(select(1))
        current = db.execute(text("SELECT version_num FROM alembic_version")).scalar()
    except Exception as e:
        db.rollback()
        return Check("database", False, f"Cannot query the database: {type(e).__name__}")
    head = _migration_head()
    if current != head:
        return Check(
            "database",
            False,
            f"The database is at migration {current}, the app expects {head}. "
            "Run `alembic upgrade head` (the app container does this on start).",
        )
    return Check("database", True, f"Reachable, migrations current ({head}).")


def check_mail(db: Session) -> Check:
    s = get_settings()
    now = datetime.now(UTC)
    oldest = db.scalar(
        select(func.min(OutboxMessage.created_at)).where(
            OutboxMessage.sent_at.is_(None), OutboxMessage.attempts < MAX_ATTEMPTS
        )
    )
    queued = (
        db.scalar(
            select(func.count(OutboxMessage.id)).where(
                OutboxMessage.sent_at.is_(None), OutboxMessage.attempts < MAX_ATTEMPTS
            )
        )
        or 0
    )
    failed = (
        db.scalar(
            select(func.count(OutboxMessage.id)).where(
                OutboxMessage.sent_at.is_(None), OutboxMessage.attempts >= MAX_ATTEMPTS
            )
        )
        or 0
    )
    if oldest is not None:
        oldest = oldest.replace(tzinfo=UTC) if oldest.tzinfo is None else oldest
        age_min = (now - oldest).total_seconds() / 60
        if age_min > s.health_mail_max_age_minutes:
            return Check(
                "mail",
                False,
                f"{queued} message(s) waiting; the oldest has been queued "
                f"{age_min:.0f} minutes (limit {s.health_mail_max_age_minutes}). The mail sender "
                "may be stopped or the mail server unreachable: see `docker compose logs mailer`.",
            )
    detail = f"{queued} queued" + (f", {failed} failed permanently (see Admin > Email)" if failed else "")
    return Check("mail", True, detail, warn=failed > 0)


def check_uploads() -> Check:
    s = get_settings()
    d = s.upload_dir
    try:
        d.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=d, prefix=".health-", delete=True) as f:
            f.write(b"ok")
            f.flush()
        usage = shutil.disk_usage(d)
    except OSError as e:
        return Check("uploads", False, f"The upload folder is not writable: {type(e).__name__}")
    free_mb = usage.free // (1024 * 1024)
    free_pct = usage.free * 100 // max(usage.total, 1)
    if free_mb < s.health_min_free_mb or free_pct < s.health_min_free_pct:
        return Check(
            "uploads",
            False,
            f"Only {free_mb} MB ({free_pct}%) free on the upload volume "
            f"(limits: {s.health_min_free_mb} MB and {s.health_min_free_pct}%).",
        )
    return Check(
        "uploads", True, f"Writable, {free_mb:,} MB ({free_pct}%) free.", warn=free_pct < 2 * s.health_min_free_pct
    )


def run_checks(db: Session, only: set[str] | None = None) -> list[Check]:
    checks: list[Check] = []
    wanted = lambda n: only is None or n in only  # noqa: E731
    if wanted("database"):
        checks.append(check_database(db))
    db_ok = all(c.ok for c in checks) or "database" not in {c.name for c in checks}
    if wanted("mail"):
        checks.append(check_mail(db) if db_ok else Check("mail", False, "Skipped: the database check failed."))
    if wanted("uploads"):
        checks.append(check_uploads())
    return checks


def overall_ok(checks: list[Check]) -> bool:
    return all(c.ok for c in checks)
