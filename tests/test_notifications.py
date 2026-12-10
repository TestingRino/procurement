"""Email notifications: submit confirmation, per-step progress, configurable reminders, admin email log."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select

from app import workflow as wf
from app.models import OutboxMessage, StepState
from tests.conftest import login
from tests.test_workflow import make_request


def mail(db, prefix=""):
    return [m for m in db.scalars(select(OutboxMessage).order_by(OutboxMessage.id)) if m.subject.startswith(prefix)]


def approve_next(db, req, user):
    step = next(s for s in sorted(req.current_steps, key=lambda s: s.sequence) if s.state == StepState.PENDING)
    wf.decide(db, req, step, user, "approve", "")


def test_requestor_gets_confirmation_and_progress_then_approved(db, users):
    req = make_request(db, users["requestor"])
    wf.submit(db, req, users["requestor"])
    sub = mail(db, "Submitted:")
    assert [m.to_addr for m in sub] == [users["requestor"].email]
    assert "WAITING NOW" in sub[0].body and "Project Lead" in sub[0].body
    assert mail(db, "Approval needed:")[0].to_addr == users["projlead"].email

    approve_next(db, req, users["projlead"])
    prog = mail(db, "Step approved:")
    assert len(prog) == 1 and prog[0].to_addr == users["requestor"].email
    assert users["projlead"].display_name in prog[0].body
    approve_next(db, req, users["proglead"])
    approve_next(db, req, users["finance"])
    # The last approval sends "Approved", not another progress email.
    assert len(mail(db, "Step approved:")) == 2 and len(mail(db, "Approved:")) >= 1


def test_requestor_emails_can_be_turned_off(db, users):
    s = wf.get_app_settings(db)
    s.notify_on_submit = s.notify_on_step = False
    req = make_request(db, users["requestor"])
    wf.submit(db, req, users["requestor"])
    approve_next(db, req, users["projlead"])
    assert not mail(db, "Submitted:") and not mail(db, "Step approved:")
    assert len(mail(db, "Approval needed:")) == 2, "approvers are always told"


def test_reminder_repeat_and_cap(db, users):
    s = wf.get_app_settings(db)
    s.reminder_after_days, s.reminder_repeat_days, s.reminder_max, s.escalate_after_days = 1, 2, 2, 0
    req = make_request(db, users["requestor"])
    wf.submit(db, req, users["requestor"])
    req.current_steps[0].pending_since = datetime(2026, 11, 2, 9, tzinfo=UTC)  # Monday
    days = [3, 4, 5, 6, 9, 10, 11]  # Tue..Fri, Mon..Wed
    sent = [wf.send_reminders(db, datetime(2026, 11, d, 9, tzinfo=UTC)) for d in days]
    assert [r for r, _ in sent] == [1, 0, 1, 0, 0, 0, 0], "every 2 business days, at most 2"
    assert all(e == 0 for _, e in sent), "escalation off"
    assert "Reminder 2 of 2" in mail(db, "Reminder:")[-1].body


def test_reminders_off(db, users):
    wf.get_app_settings(db).reminder_after_days = 0
    req = make_request(db, users["requestor"])
    wf.submit(db, req, users["requestor"])
    req.current_steps[0].pending_since = datetime(2026, 11, 2, 9, tzinfo=UTC)
    assert wf.send_reminders(db, datetime(2026, 11, 20, 9, tzinfo=UTC)) == (0, 1)


def test_admin_saves_settings_and_sees_email_log(client, db, users):
    csrf = login(client, users["buyer"])
    r = client.post(
        "/admin/routing/notifications",
        data={
            "csrf_token": csrf,
            "reminder_after_days": "3",
            "reminder_repeat_days": "2",
            "reminder_max": "4",
            "escalate_after_days": "0",
            "notify_on_step": "on",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    db.expire_all()
    s = wf.get_app_settings(db)
    assert (s.reminder_after_days, s.reminder_repeat_days, s.reminder_max, s.escalate_after_days) == (3, 2, 4, 0)
    assert s.notify_on_step and not s.notify_on_submit
    # Out-of-range values are refused with a message.
    client.post(
        "/admin/routing/notifications",
        data={
            "csrf_token": csrf,
            "reminder_after_days": "-1",
            "reminder_repeat_days": "0",
            "reminder_max": "1",
            "escalate_after_days": "1",
        },
    )
    db.expire_all()
    assert wf.get_app_settings(db).reminder_after_days == 3

    req = make_request(db, users["requestor"])
    wf.submit(db, req, users["requestor"])
    db.commit()
    page = client.get("/admin/email").text
    assert "Approval needed: Request #" in page and users["projlead"].email in page
    login(client, users["requestor"])
    assert client.get("/admin/email").status_code in (403, 404)
