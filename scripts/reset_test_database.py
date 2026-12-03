"""Empty the PostgreSQL database named by PT_DATABASE_URL (CI only: it drops everything in `public`).

Refuses to run unless the database name looks like a throwaway one, so it can never be pointed at real
data by mistake."""

from __future__ import annotations

import os
import sys

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

url = make_url(os.environ["PT_DATABASE_URL"])
if not url.get_backend_name().startswith("postgresql"):
    sys.exit("reset_test_database.py is for PostgreSQL only")
if url.host not in ("localhost", "127.0.0.1") or (url.database or "") not in ("procurement", "ptest", "pt"):
    sys.exit(f"Refusing to reset {url.host}/{url.database}: not a local throwaway test database")
engine = create_engine(url)
with engine.begin() as conn:
    conn.execute(text("DROP SCHEMA public CASCADE"))
    conn.execute(text("CREATE SCHEMA public"))
print("test database emptied")
