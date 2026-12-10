"""Logging that a SIEM can use: who did what, when, from where, without reading the database.

Three streams, all to stdout (the container's log driver forwards them):
- `procurement.access`: one line per request: method, path, status, time taken, user, client address
  and a request id (also returned in the `X-Request-ID` header, so a user's error report can be matched
  to the log). Query strings and request bodies are never logged: they can hold search terms, tokens and
  personal data. Health probes and static files are logged at DEBUG only, to keep the signal clear.
- `procurement.audit`: every audit-history event (sign-in, approval, admin edit, settings change, file
  upload...), written to the log once its transaction has committed. The database stays the system of
  record; this copy lets the SIEM alert on events without a database connection.
- `procurement.auth`, `procurement.mail` and the rest: failed sign-ins, mail failures, startup warnings.

Set PT_LOG_FORMAT=json for one JSON object per line (easiest for most SIEMs); the default is plain text.
All timestamps are UTC.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import UTC, datetime

from sqlalchemy import event
from sqlalchemy.orm import Session
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

access_log = logging.getLogger("procurement.access")
audit_log = logging.getLogger("procurement.audit")

QUIET_PREFIXES = ("/static", "/health", "/healthz")
# Attributes on a LogRecord that are not our own structured fields.
_STANDARD = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime", "taskName"}


class JsonFormatter(logging.Formatter):
    """One JSON object per line: ts (UTC, ISO 8601), level, logger, msg, plus any structured fields."""

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        out.update({k: v for k, v in record.__dict__.items() if k not in _STANDARD and not k.startswith("_")})
        if record.exc_info:
            out["exception"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str)


def configure_logging(fmt: str = "text", level: str = "INFO") -> None:
    """Idempotent: safe to call every time the app is created."""
    root = logging.getLogger()
    if fmt == "json":
        for h in list(root.handlers):
            if getattr(h, "_pt_handler", False):
                root.removeHandler(h)
        handler = logging.StreamHandler()
        handler._pt_handler = True  # type: ignore[attr-defined]
        handler.setFormatter(JsonFormatter())
        root.addHandler(handler)
        root.setLevel(level)
    else:
        logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.Formatter.converter = time.gmtime  # UTC in text logs


def one_line(value: object, limit: int = 300) -> str:
    return " ".join(str(value).split())[:limit]


class AccessLogMiddleware(BaseHTTPMiddleware):
    """Add it BETWEEN the security-headers and session middleware, so the session (and so the user) is
    available here."""

    async def dispatch(self, request: Request, call_next) -> Response:  # type: ignore[no-untyped-def]
        rid = uuid.uuid4().hex[:16]
        request.state.request_id = rid
        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            self._log(request, 500, start, rid, logging.ERROR, exc_info=True)
            raise
        status = response.status_code
        quiet = request.url.path.startswith(QUIET_PREFIXES) and status < 400
        level = (
            logging.DEBUG
            if quiet
            else logging.ERROR
            if status >= 500
            else logging.WARNING
            if status >= 400
            else logging.INFO
        )
        self._log(request, status, start, rid, level)
        response.headers["X-Request-ID"] = rid
        return response

    @staticmethod
    def _log(request: Request, status: int, start: float, rid: str, level: int, exc_info: bool = False) -> None:
        try:
            uid = request.session.get("uid")
        except (AssertionError, KeyError):  # no session middleware (tests, error paths)
            uid = None
        ms = round((time.perf_counter() - start) * 1000)
        ip = request.client.host if request.client else "-"
        # path only: never the query string or body
        access_log.log(
            level,
            "%s %s %s %dms user=%s ip=%s rid=%s",
            request.method,
            request.url.path,
            status,
            ms,
            uid or "-",
            ip,
            rid,
            extra={
                "method": request.method,
                "path": request.url.path,
                "status": status,
                "ms": ms,
                "user": uid,
                "ip": ip,
                "rid": rid,
            },
            exc_info=exc_info,
        )


def queue_audit_log(db: Session, action: str, actor: object | None, request_id: int | None, summary: str) -> None:
    """Remember an audit event; it is logged only if the transaction commits."""
    db.info.setdefault("audit_log", []).append((action, getattr(actor, "email", None), request_id, one_line(summary)))


@event.listens_for(Session, "after_commit")
def _emit_committed(session: Session) -> None:
    for action, actor, request_id, summary in session.info.pop("audit_log", []):
        audit_log.info(
            "audit action=%s actor=%s request=%s summary=%s",
            action,
            actor or "-",
            request_id or "-",
            summary,
            extra={"action": action, "actor": actor, "request": request_id, "summary": summary},
        )


@event.listens_for(Session, "after_rollback")
def _discard_rolled_back(session: Session) -> None:
    session.info.pop("audit_log", None)
