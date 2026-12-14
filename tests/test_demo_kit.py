"""Demo kit (REQ-050): docs/demo/env.example runs the demo with no secrets or network, and the sample files
in docs/demo/samples/ import as docs/demo/README.md says."""

from __future__ import annotations

import re
from pathlib import Path

from app import history_import as hi
from app.config import Settings
from app.importer import read_table

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "docs" / "demo"
SECRET_WORDS = ("SECRET", "PASSWORD", "API_KEY", "CLIENT_ID", "SMTP_USERNAME")


def demo_settings() -> dict[str, str]:
    pairs = {}
    for line in (DEMO / "env.example").read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            key, _, value = line.partition("=")
            assert "#" not in value, f"{key}: docker's --env-file keeps a trailing comment in the value"
            pairs[key] = value
    return pairs


def test_REQ_050_demo_settings_need_no_secrets_and_start_in_development(monkeypatch):
    """Requirement REQ-050: the demo starts from docs/demo/env.example unchanged: development rules,
    fictional SAM.gov data, email to the log, the sender in the container, and nothing secret to fill in."""
    pairs = demo_settings()
    assert not [k for k in pairs if any(w in k for w in SECRET_WORDS)]
    assert pairs["PT_SEED_DEMO_USERS"] == pairs["PT_SEED_DEMO_DATA"] == pairs["PT_RUN_MAILER"] == "true"
    monkeypatch.delenv("PT_AUTH_MODE", raising=False)
    for k, v in pairs.items():
        monkeypatch.setenv(k, v)
    s = Settings()
    assert s.env == "development" and s.auth_mode == "dev" and s.sam_demo and s.mail_backend == "log"
    assert s.pilot_order_override


def test_REQ_050_sample_pr_log_previews_every_outcome_on_top_of_the_demo_data(db):
    from app.demo_data import create_demo_requests

    create_demo_requests(db)  # the demo's own history rows must not swallow a sample row as a duplicate
    data = (DEMO / "samples" / "pr-log-sample.csv").read_bytes()
    plan = hi.plan_pr_log(db, read_table("pr-log-sample.csv", data))
    assert [c.action for c in plan.changes] == ["add"] * 4
    outcome = {c.number: c.details[0].split(",")[0] for c in plan.changes}
    assert outcome == {"D71-26": "closed", "D72-26": "ordered", "D73-26": "cancelled", "D74-26": "approved"}
    assert any("placeholder" in d for d in plan.changes[2].details)


def test_REQ_050_sample_pr_form_becomes_a_draft(db, users):
    data = (DEMO / "samples" / "pr-form-sample.xlsx").read_bytes()
    req, _notes = hi.draft_from_pr_form(db, data, "pr-form-sample.xlsx", users["requestor"])
    assert len(req.lines) == 2 and req.account.number == "7150-500-510" and str(req.total) == "1012.48"


def test_REQ_050_sample_vendor_document_is_a_pdf():
    assert (DEMO / "samples" / "vendor-document-sample.pdf").read_bytes().startswith(b"%PDF-")


def test_REQ_051_sqlite_pages_read_while_another_process_writes(tmp_path):
    """Requirement REQ-051: on SQLite (development, the demo, staging) a page can read while another process
    holds the write lock, as the mail sender does while it sends the demo's queued email at every start. In
    rollback-journal mode pages waited 5 s and failed with "database is locked"."""
    import sqlite3

    from app.db import _make_engine

    path = tmp_path / "demo.db"
    engine = _make_engine(f"sqlite:///{path}")
    with engine.begin() as c:
        c.exec_driver_sql("CREATE TABLE t (x INTEGER)")
        c.exec_driver_sql("INSERT INTO t VALUES (1)")
    writer = sqlite3.connect(path, timeout=0.1, isolation_level=None)
    writer.execute("BEGIN EXCLUSIVE")  # the lock a commit holds
    writer.execute("INSERT INTO t VALUES (2)")
    try:
        with engine.connect() as c:
            assert c.exec_driver_sql("SELECT count(*) FROM t").scalar() == 1
    finally:
        writer.rollback()
        writer.close()
        engine.dispose()


def test_REQ_052_ops_examples_list_every_setting():
    """Requirement REQ-052: deploy/env.example and deploy/app_secrets.example.sh between them list every
    PT_ setting, so a server's settings are filled in from the examples, not worked out from the code.
    compose.yml and the image set the rest themselves."""
    set_by_compose_or_image = {"PT_ENV", "PT_AUTH_MODE", "PT_DATABASE_URL", "PT_UPLOAD_DIR"}
    listed = set()
    for name in ("env.example", "app_secrets.example.sh"):
        listed |= set(re.findall(r"\b(PT_[A-Z_]+)=", (ROOT / "deploy" / name).read_text()))
    assert {"PT_" + n.upper() for n in Settings.model_fields} - listed == set_by_compose_or_image
