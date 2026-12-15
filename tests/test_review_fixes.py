"""Regression tests for the technical review: gate-bearing uploads, mail robustness, hostile input,
and request locking. Each test fails against the code as it was before the review."""

from __future__ import annotations

import ast
import re
import smtplib
import threading
import time
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

from app import mailer
from app import purchasing as pu
from app import workflow as wf
from app.config import get_settings
from app.models import (
    ApprovalStep,
    AuditEvent,
    CostType,
    OutboxMessage,
    PurchaseRequest,
    RequestStatus,
    StepState,
    User,
)
from app.web.common import MAX_MONEY, opt_int, parse_money, parse_qty
from tests.conftest import login, requires_postgres
from tests.test_lifecycle import approve_all
from tests.test_web import form_data
from tests.test_workflow import make_request

PDF = {"file": ("scan.pdf", b"%PDF-1.4 test", "application/pdf")}


# ------------------------------------------------------------------ 1. gate-bearing uploads


def approved_and_accepted(db, users):
    req = make_request(db, users["requestor"])
    wf.submit(db, req, users["requestor"])
    approve_all(db, req, users)
    pu.accept(db, req, users["buyer"])
    db.commit()
    return req


@pytest.mark.parametrize(
    "category",
    [
        "SAM entity report",
        "SAM exclusions report",
        "Size and socio form",
        "RFQ",
        "Executed PO",
        "Purchase order",
        "Invoice",
        "W-9",
    ],
)
def test_requestor_cannot_attach_files_that_satisfy_the_order_checklist(client, db, users, category):
    req = approved_and_accepted(db, users)
    csrf = login(client, users["requestor"])
    r = client.post(
        f"/requests/{req.id}/files", data={"csrf_token": csrf, "category": category}, files=PDF, follow_redirects=False
    )
    assert r.status_code == 303
    db.expire_all()
    assert not db.get(PurchaseRequest, req.id).attachments, "nothing was stored"
    assert "Only a Procurement Rep" in client.get(f"/requests/{req.id}").text


def test_rep_can_attach_them_and_requestor_keeps_the_ordinary_categories(client, db, users):
    req = approved_and_accepted(db, users)
    csrf = login(client, users["buyer"])
    client.post(f"/requests/{req.id}/files", data={"csrf_token": csrf, "category": "SAM entity report"}, files=PDF)
    csrf = login(client, users["requestor"])
    for cat in ("Quote", "Screenshot / spec", "Other", "Sole-source justification"):
        client.post(f"/requests/{req.id}/files", data={"csrf_token": csrf, "category": cat}, files=PDF)
    db.expire_all()
    assert sorted(a.category for a in db.get(PurchaseRequest, req.id).attachments) == sorted(
        ["SAM entity report", "Quote", "Screenshot / spec", "Other", "Sole-source justification"]
    )
    page = client.get(f"/requests/{req.id}").text
    options = re.search(r'<select name="category">(.*?)</select>', page, re.S).group(1)
    assert "Quote" in options and "SAM entity report" not in options and "Executed PO" not in options


def test_an_admin_cannot_satisfy_checks_on_their_own_request(client, db, users):
    req = make_request(db, users["buyer"])  # the Rep is the requestor
    db.commit()
    csrf = login(client, users["buyer"])
    client.post(f"/requests/{req.id}/files", data={"csrf_token": csrf, "category": "SAM entity report"}, files=PDF)
    db.expire_all()
    assert not db.get(PurchaseRequest, req.id).attachments


# ------------------------------------------------------------------ 2. mail robustness


def outbox(db, subject, to="a@example.com"):
    m = OutboxMessage(to_addr=to, subject=subject, body="body")
    db.add(m)
    db.commit()
    return m


class FakeSMTP:
    sent: list[str] = []
    down = False

    def __init__(self, *a, **k):
        if FakeSMTP.down:
            raise ConnectionRefusedError("connection refused")

    def starttls(self, **k): ...
    def login(self, *a): ...
    def quit(self): ...

    def send_message(self, em):
        FakeSMTP.sent.append(em["Subject"])


@pytest.fixture()
def smtp(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "mail_backend", "smtp")
    monkeypatch.setattr(s, "smtp_host", "smtp.invalid")
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    FakeSMTP.sent, FakeSMTP.down = [], False
    return s


def test_subjects_and_addresses_are_cleaned_when_queued(db, users):
    wf.queue_mail(
        db,
        ["good@example.com", "bad@example.com\nBcc: x@example.com", "no-at-sign", "a b@example.com"],
        "Line one\r\nBcc: attacker@example.com   and   spaces",
        "body",
    )
    db.flush()
    msgs = db.scalars(select(OutboxMessage)).all()
    assert [m.to_addr for m in msgs] == ["good@example.com"]
    assert msgs[0].subject == "Line one Bcc: attacker@example.com and spaces"
    wf.queue_mail(db, ["x@example.com"], "s" * 1000, "b")
    db.flush()
    assert max(len(m.subject) for m in db.scalars(select(OutboxMessage))) <= 250


def test_one_bad_message_does_not_stop_the_others(db, smtp):
    bad = outbox(db, "Bad\nsubject")  # bypasses queue_mail on purpose
    good = outbox(db, "Good subject")
    sent, failed = mailer.send_pending(db)
    assert (sent, failed) == (1, 1) and FakeSMTP.sent == ["Good subject"]
    db.refresh(bad)
    db.refresh(good)
    assert good.sent_at is not None and bad.sent_at is None and bad.attempts == 1 and "linefeed" in bad.last_error
    for _ in range(10):
        mailer.send_pending(db)
    db.refresh(bad)
    assert bad.attempts == mailer.MAX_ATTEMPTS, "a bad message is given up on after the maximum, not retried forever"


def test_mail_server_outage_loses_nothing(db, smtp):
    m1, _m2 = outbox(db, "One"), outbox(db, "Two")
    FakeSMTP.down = True
    for _ in range(20):  # ten minutes of 30-second rounds
        assert mailer.send_pending(db) == (0, 0)
    db.refresh(m1)
    assert m1.attempts == 0 and "Mail server unavailable" in m1.last_error
    FakeSMTP.down = False
    assert mailer.send_pending(db) == (2, 0)
    assert FakeSMTP.sent == ["One", "Two"]


def test_the_mail_loop_survives_an_unexpected_error(db, monkeypatch):
    from app import cli

    calls = {"n": 0}

    def flaky(_db):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        raise KeyboardInterrupt  # stop the loop after the second round

    monkeypatch.setattr(mailer, "send_pending", flaky)
    monkeypatch.setattr(cli, "SessionLocal", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)

    class Stop:
        def is_set(self):
            return False

        def set(self): ...

        def wait(self, _t):
            return False

    monkeypatch.setattr(cli.threading, "Event", Stop)
    with pytest.raises(KeyboardInterrupt):
        cli.main(["send-mail", "--loop"])
    assert calls["n"] == 2, "the first error did not end the loop"


# ------------------------------------------------------------------ 3. hostile input


def test_number_limits():
    errors: list[str] = []
    assert parse_money("1,234.50", "x", errors) == Decimal("1234.50") and not errors
    assert parse_money(str(MAX_MONEY), "x", errors) == MAX_MONEY and not errors
    for bad in ("1000000000000", "1e30", "NaN", "Infinity", "-Infinity", "9" * 5000, "abc"):
        errors.clear()
        assert parse_money(bad, "Price", errors) is None and errors, bad
        assert "Price" in errors[0]
    errors.clear()
    assert parse_qty("-5", "q", errors) == Decimal("-5.00") and not errors, "returns may be negative"
    assert parse_qty("99999999999", "q", errors) is None and errors
    assert opt_int("12") == 12 and opt_int("2147483647") == 2147483647
    for bad in ("2147483648", "99999999999999999999", "9" * 5000, "²", "٣", "-1", "", "1.5", None):
        assert opt_int(bad) is None, bad


def test_oversized_values_are_form_errors_not_server_errors(client, db, users):
    csrf = login(client, users["requestor"])
    for field, value in (
        ("line_unit_price", ["99999999999999"]),
        ("line_quantity", ["1e30"]),
        ("shipping", "1" * 40),
        ("sales_tax", "NaN"),
    ):
        r = client.post("/requests/new", data=form_data(db, csrf, **{field: value}))
        assert r.status_code == 422 and ("too large" in r.text or "is not a number" in r.text), field
    r = client.post(
        "/requests/new",
        data=form_data(db, csrf, line_quantity=["9999999999", ""], line_unit_price=["999999999999", ""]),
    )
    assert r.status_code == 422 and "total is too large" in r.text
    r = client.post("/requests/new", data=form_data(db, csrf, quotes_received="99999999999"), follow_redirects=False)
    assert r.status_code in (303, 422)
    assert db.scalar(select(PurchaseRequest)) is None or db.scalar(select(PurchaseRequest)).quotes_received is None


def test_nul_characters_and_huge_ids_are_refused_cleanly(client, db, users):
    csrf = login(client, users["requestor"])
    assert client.post("/requests/new", data=form_data(db, csrf, title="a\x00b")).status_code == 400
    assert client.get("/admin?q=%00").status_code in (400, 403)
    assert client.get("/requests/99999999999999999999").status_code == 400
    assert client.get("/requests/2147483648/edit").status_code in (400, 404)  # 400 on PostgreSQL, 404 on SQLite
    assert client.get("/requests/" + "9" * 5000).status_code in (400, 404, 422)
    # An id typed into a form is just "not found", never a crash.
    csrf = login(client, users["buyer"])
    req = make_request(db, users["requestor"])
    db.commit()
    for v in ("99999999999999999999", "9" * 5000, "²"):
        r = client.post(
            f"/admin/requests/{req.id}/buyer", data={"csrf_token": csrf, "buyer_id": v}, follow_redirects=False
        )
        assert r.status_code == 303, v


def test_title_line_breaks_are_collapsed(client, db, users):
    csrf = login(client, users["requestor"])
    client.post("/requests/new", data=form_data(db, csrf, title="Chairs\nfor   the\r\nlab"))
    assert db.scalar(select(PurchaseRequest)).title == "Chairs for the lab"


# ------------------------------------------------------------------ 4. locking


def test_every_state_changing_request_route_locks_the_request():
    """A new POST handler that loads a request without lock=True would reintroduce the race."""
    root = Path(__file__).resolve().parents[1] / "app" / "web"
    checked = 0
    for path in [root / "requests.py", *sorted((root / "admin").glob("*.py"))]:
        name, loader = path.name, "load_request"
        tree = ast.parse(path.read_text())
        for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            is_post = any(isinstance(d, ast.Call) and getattr(d.func, "attr", "") == "post" for d in fn.decorator_list)
            if not is_post:
                continue
            for call in [c for c in ast.walk(fn) if isinstance(c, ast.Call) and getattr(c.func, "id", "") == loader]:
                checked += 1
                assert any(k.arg == "lock" and getattr(k.value, "value", None) is True for k in call.keywords), (
                    f"{name}:{fn.name} loads a request for writing without lock=True"
                )
    assert checked >= 25


@requires_postgres
def test_two_people_deciding_the_same_step_are_serialised(db, users):
    """Both HR / Executive members approve the same step at the same moment. Without the row lock both
    succeed (the step is "approved" twice and the last writer wins); with it the second is told the
    step is already decided."""
    from app import db as dbmod
    from app.web.requests import lock_request

    req = make_request(db, users["requestor"], CostType.INDIRECT)
    wf.submit(db, req, users["requestor"])
    db.commit()
    req_id = req.id
    step_id = next(s.id for s in req.current_steps if s.state == StepState.PENDING)
    ids = {"hr": users["hr"].id, "exec": users["exec"].id}
    results: dict[str, str] = {}
    holding = threading.Event()

    def act(who: str, hold: bool) -> None:
        s = dbmod.SessionLocal()
        try:
            r = lock_request(s, req_id)
            step = s.get(ApprovalStep, step_id)  # loaded after the lock, so it is current
            if hold:
                holding.set()
                time.sleep(0.8)  # the other approver clicks while this transaction is still open
            try:
                wf.decide(s, r, step, s.get(User, ids[who]), "approve", "")
                s.commit()
                results[who] = "approved"
            except wf.WorkflowError as e:
                s.rollback()
                results[who] = str(e)
        finally:
            s.close()

    first = threading.Thread(target=act, args=("hr", True))
    first.start()
    assert holding.wait(10)
    second = threading.Thread(target=act, args=("exec", False))
    second.start()
    first.join(20)
    second.join(20)
    assert results["hr"] == "approved"
    assert "not the current step" in results["exec"], results
    db.expire_all()
    approvals = [
        e for e in db.scalars(select(AuditEvent).where(AuditEvent.request_id == req_id)) if e.action == "step_approved"
    ]
    assert len(approvals) == 1
    assert db.get(PurchaseRequest, req_id).status in (RequestStatus.IN_APPROVAL, RequestStatus.APPROVED)


@requires_postgres
def test_double_submit_starts_one_approval_round(db, users):
    from app import db as dbmod
    from app.web.requests import lock_request

    req = make_request(db, users["requestor"])
    db.commit()
    req_id = req.id
    outcomes: list[str] = []
    holding = threading.Event()

    def submit(hold: bool) -> None:
        s = dbmod.SessionLocal()
        try:
            r = lock_request(s, req_id)
            if hold:
                holding.set()
                time.sleep(0.6)
            try:
                wf.submit(s, r, s.get(User, users["requestor"].id))
                s.commit()
                outcomes.append("submitted")
            except wf.WorkflowError as e:
                s.rollback()
                outcomes.append(str(e))
        finally:
            s.close()

    a = threading.Thread(target=submit, args=(True,))
    a.start()
    assert holding.wait(10)
    b = threading.Thread(target=submit, args=(False,))
    b.start()
    a.join(20)
    b.join(20)
    assert sorted(outcomes)[0].startswith("This request has already been submitted") and "submitted" in outcomes
    db.expire_all()
    assert db.get(PurchaseRequest, req_id).approval_round == 1


# ------------------------------------------------------------------ import status, tracker, sign-in audit, PO review


def test_cancelled_orders_in_the_log_are_not_imported_as_ordered():
    from app.history_import import _status_for as status_for
    from app.history_import import looks_cancelled

    st = RequestStatus
    # as written in the real PR Log
    assert status_for("Order Canceled", "", "297", True, "7/18/2025 - Order started online") == st.CANCELLED
    assert status_for("N/A", "N/A", "0", True, "11/29/23 - PR Canceled - Decision by Administration") == st.CANCELLED
    assert status_for("", "2025-105", "100", True, "Cancelled") == st.CANCELLED
    assert status_for("", "", "", True, "7/21/26: CANCELLED") == st.CANCELLED
    assert status_for("ORDER CANCELED 1/28/2025", "N/A", "", True, "") == st.CANCELLED
    # a received date wins: the note is about one line item or a backorder
    assert (
        status_for("2023-02-28", "2023-120", "50", True, "2/10/23 - PO Change Order 01 issued to cancel Line Item 4.")
        == st.CLOSED
    )
    # only the newest note counts; an old cancellation followed by a re-order is live
    assert not looks_cancelled("", "9/30/24 Re-ordered from another vendor\n9/19/24 Order canceled, wrong item")
    assert status_for("", "2025-001", "100", True, "9/30/24 Re-ordered\n9/19/24 canceled") == st.ORDERED


def test_the_tracker_keeps_imported_history_out_of_the_rep_queues(client, db, users):
    from app.history_import import apply_pr_log

    hdr = [
        "PR NO.",
        "PR DATE",
        "REQUESTOR (LAST NAME, FIRST NAME)",
        "PR TOTAL",
        "PO NO.",
        "FINAL ORDER AMOUNT",
        "VENDOR",
        "DESCRIPTION",
        "ORDER RECEIVED DATE(S)",
        "STATUS/NOTES",
    ]
    rows = [
        hdr,
        ["001-26", "7/10/25", "Lee, Jordan", "300", "2026-001", "300", "Amazon", "Old open order", "", "Ordered"],
        ["002-26", "7/11/25", "Lee, Jordan", "50", "", "50", "Amazon", "Old cancelled order", "", "Cancelled"],
    ]
    apply_pr_log(db, rows, users["finance"], "log.csv")
    live = make_request(db, users["requestor"])
    wf.submit(db, live, users["requestor"])
    approve_all(db, live, users)
    db.commit()
    statuses = {r.pr_number: r.status for r in db.scalars(select(PurchaseRequest)) if r.imported_from}
    assert statuses == {"001-26": RequestStatus.ORDERED, "002-26": RequestStatus.CANCELLED}
    login(client, users["buyer"])
    page = client.get("/admin/queue").text
    waiting = page.split("Waiting for a Procurement Rep")[1].split("My PRs")[0]
    assert f"/requests/{live.id}" in waiting and "Old open order" not in waiting
    imported = page.split("Imported history still open")[1]
    assert "Old open order" in imported and "Old cancelled order" not in imported


def test_sign_ins_are_audited_and_failures_logged(db, users, monkeypatch, caplog):
    import logging

    from fastapi.testclient import TestClient

    from app.auth import set_local_password
    from app.main import create_app

    monkeypatch.delenv("PT_AUTH_MODE", raising=False)
    for k, v in {
        "PT_ENV": "staging",
        "PT_SESSION_SECRET": "s" * 48,
        "PT_LOCAL_AUTH": "true",
        "PT_LOCAL_ADMIN_EMAIL": "boss@example.com",
        "PT_LOCAL_ADMIN_PASSWORD": "-".join(["a", "b", "c", "d", "e"]),
    }.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    pw = "-".join(["quiet", "harbor", "lantern", "river"])
    assert not set_local_password(db, users["requestor"], pw, actor=users["buyer"], temporary=False)
    db.commit()
    with (
        TestClient(create_app(), base_url="https://testserver") as c,
        caplog.at_level(logging.WARNING, "procurement.auth"),
    ):

        def attempt(email, password):
            page = c.get("/login").text
            token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
            return c.post(
                "/login", data={"csrf_token": token, "email": email, "password": password}, follow_redirects=False
            )

        assert attempt("requestor@example.com", "wrong-password").status_code == 401
        assert attempt("requestor@example.com\nforged: line", "wrong-password").status_code == 401
        failures = [r.getMessage() for r in caplog.records if "failed sign-in" in r.getMessage()]
        assert len(failures) == 2 and "wrong password" in failures[0] and "unknown account" in failures[1]
        assert all("\n" not in f for f in failures) and "\\n" in failures[1], (
            "the address is quoted: a line break can't forge a log line"
        )
        assert "wrong-password" not in caplog.text, "never the password"
        # the right address
        page = c.get("/login").text
        token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        assert (
            c.post(
                "/login",
                data={"csrf_token": token, "email": "requestor@example.com", "password": pw},
                follow_redirects=False,
            ).status_code
            == 303
        )
    get_settings.cache_clear()
    assert any(e.action == "login" and "requestor@example.com" in e.summary for e in db.scalars(select(AuditEvent)))
    assert not any(pw in e.summary + str(e.details) for e in db.scalars(select(AuditEvent)))


def test_only_procurement_admins_in_the_review_group_can_review_a_po(db, users):
    from app.models import ApprovalGroup

    req = make_request(db, users["requestor"], amount="12000.00")
    pm = db.scalar(select(ApprovalGroup).where(ApprovalGroup.name == "Procurement Management"))
    pm.members.append(users["finance"])  # a finance admin, not a procurement admin
    pm.members.append(users["hr"])  # an ordinary user
    req.po_review_state, req.po_prepared_by = "pending", users["buyer"]
    db.flush()
    assert not pu.can_review_po(db, req, users["hr"]) and not pu.can_review_po(db, req, users["finance"])
    assert pu.can_review_po(db, req, users["buyer2"])
    assert not pu.can_review_po(db, req, users["buyer"]), "not the preparer"
    assert "at least two" in wf.po_review_warning(db), (
        "only one procurement admin besides the preparer is not enough... "
    )
    pm.members.remove(users["buyer2"])
    db.flush()
    assert "at least two" in wf.po_review_warning(db)
