"""Database engine and session handling (SQLAlchemy 2, synchronous)."""

from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    pass


_engine: Engine | None = None
_SessionLocal: sessionmaker[Session] | None = None


def _sqlite_pragmas(dbapi_conn, _rec) -> None:  # type: ignore[no-untyped-def]
    # SQLite ignores foreign keys unless asked; PostgreSQL always enforces them.
    dbapi_conn.execute("PRAGMA foreign_keys=ON")
    # WAL: pages keep reading while the mail sender or another worker writes (rollback-journal mode
    # made them fail with "database is locked" while the demo's queued email went out).
    dbapi_conn.execute("PRAGMA journal_mode=WAL")


def _make_engine(url: str) -> Engine:
    if url.startswith("sqlite"):
        engine = create_engine(url, connect_args={"check_same_thread": False})
        event.listen(engine, "connect", _sqlite_pragmas)
        return engine
    return create_engine(url, pool_pre_ping=True)


def init_engine(url: str | None = None) -> Engine:
    global _engine, _SessionLocal
    _engine = _make_engine(url or get_settings().database_url)
    _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)
    return _engine


def get_engine() -> Engine:
    if _engine is None:
        init_engine()
    if _engine is None:
        raise RuntimeError("database engine failed to initialise")
    return _engine


def SessionLocal() -> Session:  # noqa: N802 - reads like a class at call sites
    if _SessionLocal is None:
        init_engine()
    if _SessionLocal is None:
        raise RuntimeError("database session factory failed to initialise")
    return _SessionLocal()


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
