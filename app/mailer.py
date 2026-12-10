"""Send queued emails from the outbox table.

Run continuously as its own process: `python -m app.cli send-mail --loop`.

Two kinds of failure are treated differently:
- The mail *server* can't be reached or refuses the login: nothing is wrong with the messages, so
  they stay queued and are tried again next round without using up their attempts. An outage of any
  length loses nothing.
- *One message* is refused or malformed: it is retried up to MAX_ATTEMPTS times, then left in the
  outbox marked failed (Admin > Email shows why). It never blocks the messages behind it.
"""

from __future__ import annotations

import contextlib
import logging
import smtplib
import ssl
from datetime import UTC, datetime
from email.message import EmailMessage

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import OutboxMessage

log = logging.getLogger("procurement.mail")
MAX_ATTEMPTS = 5

# Errors about one message (bad header, refused recipient, rejected content). Everything else that
# is an OSError (smtplib.SMTPException is one) means the server can't be used right now.
_BAD_MESSAGE = (ValueError, UnicodeError, smtplib.SMTPRecipientsRefused, smtplib.SMTPDataError)


def _connect(s) -> smtplib.SMTP:  # type: ignore[no-untyped-def]
    smtp = smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=30)
    if s.smtp_starttls:
        smtp.starttls(context=ssl.create_default_context())
    if s.smtp_username:
        smtp.login(s.smtp_username, s.smtp_password)
    return smtp


def _build(s, m: OutboxMessage) -> EmailMessage:  # type: ignore[no-untyped-def]
    em = EmailMessage()
    em["From"] = s.mail_from
    em["To"] = m.to_addr
    em["Subject"] = m.subject
    em.set_content(m.body)
    return em


def _record_failure(m: OutboxMessage, e: Exception) -> None:
    m.attempts += 1
    m.last_error = f"{type(e).__name__}: {e}"[:1000]
    log.warning("mail to %s failed (attempt %d of %d): %s", m.to_addr, m.attempts, MAX_ATTEMPTS, e)


def send_pending(db: Session) -> tuple[int, int]:
    """Send up to 100 queued messages. Returns (sent, failed); a server outage counts as neither."""
    s = get_settings()
    msgs = db.scalars(
        select(OutboxMessage)
        .where(OutboxMessage.sent_at.is_(None), OutboxMessage.attempts < MAX_ATTEMPTS)
        .order_by(OutboxMessage.id)
        .limit(100)
    ).all()
    sent = failed = 0
    smtp: smtplib.SMTP | None = None
    try:
        for m in msgs:
            try:
                if s.mail_backend == "log":
                    log.info("MAIL to=%s subject=%s\n%s", m.to_addr, m.subject, m.body)
                else:
                    em = _build(s, m)  # a bad header raises ValueError here, before any network use
                    if smtp is None:
                        smtp = _connect(s)
                    smtp.send_message(em)
                m.sent_at = datetime.now(UTC)
                m.last_error = ""
                sent += 1
            except _BAD_MESSAGE as e:
                failed += 1
                _record_failure(m, e)
            except OSError as e:
                # Can't reach, log in to, or use the mail server. Leave this and the rest queued.
                m.last_error = f"Mail server unavailable: {type(e).__name__}: {e}"[:1000]
                log.warning(
                    "mail server unavailable (%s: %s); %d message(s) stay queued",
                    type(e).__name__,
                    e,
                    len(msgs) - sent - failed,
                )
                db.commit()
                break
            except Exception as e:
                failed += 1
                _record_failure(m, e)
            db.commit()
    finally:
        if smtp is not None:
            with contextlib.suppress(OSError, smtplib.SMTPException):
                smtp.quit()
    return sent, failed
