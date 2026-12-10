"""The logging contract: who did what is visible to a SIEM, and secrets never are."""

from __future__ import annotations

import io
import json
import logging
import re
import time

import pytest
from starlette.testclient import TestClient

from app import workflow as wf
from app.main import create_app
from app.observability import JsonFormatter, configure_logging
from tests.conftest import login
from tests.test_web import form_data, web_submit
from tests.test_workflow import make_request


def records(caplog, logger):
    return [r for r in caplog.records if r.name == logger]


def test_access_log_has_user_status_timing_and_request_id(client, users, caplog):
    caplog.set_level(logging.INFO)
    login(client, users["requestor"])
    caplog.clear()
    r = client.get("/")
    line = records(caplog, "procurement.access")[-1]
    assert (line.method, line.path, line.status) == ("GET", "/", 200)
    assert line.user == users["requestor"].id and line.ip and line.ms >= 0
    assert line.rid == r.headers["X-Request-ID"] and re.fullmatch(r"[0-9a-f]{16}", line.rid)
    assert f"user={users['requestor'].id}" in line.getMessage()


def test_anonymous_requests_are_logged_without_a_user(client, caplog):
    caplog.set_level(logging.INFO)
    client.get("/login", follow_redirects=False)
    line = [r for r in records(caplog, "procurement.access") if r.path in ("/login", "/dev-login")][-1]
    assert line.user is None and "user=-" in line.getMessage()


def test_query_strings_and_bodies_are_never_logged(client, users, caplog):
    caplog.set_level(logging.DEBUG)
    login(client, users["requestor"])
    client.get("/?q=confidential-search-term&token=abc123")
    client.post("/requests/new", data={"title": "secret-title-text", "csrf_token": "x"})
    text = " ".join(
        r.getMessage() + json.dumps(r.__dict__.get("path", "")) for r in records(caplog, "procurement.access")
    )
    for secret in ("confidential-search-term", "abc123", "secret-title-text"):
        assert secret not in text


def test_error_levels_and_quiet_paths(client, users, caplog):
    caplog.set_level(logging.INFO)
    client.get("/health")
    client.get("/static/app.css")
    assert not [r for r in records(caplog, "procurement.access") if r.path in ("/health", "/static/app.css")], (
        "probes and static files are DEBUG only"
    )
    login(client, users["requestor"])
    client.get("/nonexistent-page")
    assert records(caplog, "procurement.access")[-1].levelno == logging.WARNING  # 404
    assert client.get("/admin").status_code == 403
    assert records(caplog, "procurement.access")[-1].levelno == logging.WARNING  # 403 is worth seeing


def test_an_unhandled_error_is_logged_with_the_user_and_a_request_id(db, users, caplog):
    caplog.set_level(logging.INFO)
    app = create_app()

    def boom():
        raise RuntimeError("deliberate test failure")

    app.add_api_route("/boom", boom)
    c = TestClient(app, raise_server_exceptions=False)
    page = c.get("/dev-login").text
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    c.post("/dev-login", data={"csrf_token": token, "user_id": users["requestor"].id})
    r = c.get("/boom")
    assert r.status_code == 500
    line = [x for x in records(caplog, "procurement.access") if x.path == "/boom"][-1]
    assert line.levelno == logging.ERROR and line.status == 500 and line.user == users["requestor"].id
    assert line.exc_info and "deliberate test failure" in str(line.exc_info[1])


def test_committed_audit_events_are_logged_and_rolled_back_ones_are_not(db, users, caplog):
    caplog.set_level(logging.INFO, "procurement.audit")
    req = make_request(db, users["requestor"])
    wf.audit(db, req, users["requestor"], "kept_event", "this transaction commits\nsecond line")
    assert not records(caplog, "procurement.audit"), "nothing is logged before the commit"
    db.commit()
    wf.audit(db, req, users["requestor"], "dropped_event", "this transaction rolls back")
    db.rollback()
    db.commit()
    lines = records(caplog, "procurement.audit")
    assert [x.action for x in lines] == ["kept_event"]
    assert lines[0].actor == users["requestor"].email and lines[0].request == req.id
    assert "second line" in lines[0].summary and "\n" not in lines[0].getMessage()


def test_real_workflow_actions_reach_the_log(client, db, users, caplog):
    caplog.set_level(logging.INFO, "procurement.audit")
    csrf = login(client, users["requestor"])
    r = client.post("/requests/new", data=form_data(db, csrf, action="save"), follow_redirects=False)
    req_id = int(re.search(r"/requests/(\d+)", r.headers["location"]).group(1))
    web_submit(client, csrf, req_id)
    actions = [x.action for x in records(caplog, "procurement.audit")]
    assert "created" in actions and "submitted" in actions and "round_started" in actions


def test_sign_in_and_failures_are_in_the_log_without_the_password(db, users, monkeypatch, caplog):
    from app.auth import set_local_password
    from app.config import get_settings

    caplog.set_level(logging.INFO)
    monkeypatch.delenv("PT_AUTH_MODE", raising=False)
    for k, v in {"PT_ENV": "staging", "PT_SESSION_SECRET": "s" * 48, "PT_LOCAL_AUTH": "true"}.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    good = "-".join(["quiet", "harbor", "lantern", "river"])
    bad = "-".join(["definitely", "wrong", "phrase", "x"])
    assert not set_local_password(db, users["requestor"], good, actor=users["buyer"], temporary=False)
    db.commit()
    with TestClient(create_app(), base_url="https://testserver") as c:
        for pw in (bad, good):
            tok = re.search(r'name="csrf_token" value="([^"]+)"', c.get("/login").text).group(1)
            c.post(
                "/login",
                data={"csrf_token": tok, "email": "requestor@example.com", "password": pw},
                follow_redirects=False,
            )
    get_settings.cache_clear()
    everything = "\n".join(r.getMessage() for r in caplog.records)
    assert "failed sign-in" in everything and "action=login" in everything
    assert good not in everything and bad not in everything
    assert "pt_session" not in everything, "session cookies are never logged"


def test_json_format_is_valid_utc_and_structured():
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(JsonFormatter())
    log = logging.getLogger("procurement.test-json")
    log.propagate = False
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.info("audit action=%s", "x", extra={"action": "x", "request": 7})
    try:
        raise ValueError("bad")
    except ValueError:
        log.exception("failed")
    first, second = (json.loads(line) for line in buf.getvalue().splitlines() if line.startswith("{"))
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", first["ts"])
    assert first["level"] == "INFO" and first["logger"] == "procurement.test-json"
    assert first["msg"] == "audit action=x" and first["action"] == "x" and first["request"] == 7
    assert second["level"] == "ERROR" and "ValueError: bad" in second["exception"]


def test_configure_logging_is_idempotent_and_utc():
    root = logging.getLogger()
    before = list(root.handlers)
    try:
        configure_logging("json")
        configure_logging("json")
        ours = [h for h in root.handlers if getattr(h, "_pt_handler", False)]
        assert len(ours) == 1 and isinstance(ours[0].formatter, JsonFormatter)
        assert logging.Formatter.converter is time.gmtime
    finally:
        root.handlers[:] = before
        configure_logging("text")


@pytest.mark.parametrize("flag", ["--no-access-log", "--no-server-header"])
def test_uvicorn_is_started_with_the_logging_flags(flag):
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    for f in ("docker/entrypoint.sh", "deploy/compose.yml"):
        assert flag in (root / f).read_text(), f"{f} should start uvicorn with {flag}"


def test_the_error_page_shows_the_reference_that_is_in_the_log(client, users, caplog):
    caplog.set_level(logging.INFO)
    login(client, users["requestor"])
    r = client.get("/admin")  # 403 error page
    rid = r.headers["X-Request-ID"]
    assert f"<code>{rid}</code>" in r.text
    assert any(getattr(x, "rid", None) == rid for x in records(caplog, "procurement.access"))
