"""CSRF protection and HTTP security headers."""

from __future__ import annotations

import hmac
import secrets
from urllib.parse import unquote

from fastapi import HTTPException, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp

CSRF_SESSION_KEY = "csrf"
CSRF_FIELD = "csrf_token"
CSRF_HEADER = "X-CSRF-Token"

# No inline scripts or styles anywhere: htmx is served from /static and its indicator
# styles are disabled in base.html, so a strict policy works.
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
)


def csrf_token(request: Request) -> str:
    tok = request.session.get(CSRF_SESSION_KEY)
    if not tok:
        tok = secrets.token_urlsafe(32)
        request.session[CSRF_SESSION_KEY] = tok
    return tok


async def verify_csrf(request: Request) -> None:
    """Dependency for every state-changing route."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    form = await request.form()  # parsed once; the route reads the same cached form
    for key, value in form.multi_items():
        # PostgreSQL refuses NUL characters in text, and no real form field contains one.
        if "\x00" in key or (isinstance(value, str) and "\x00" in value):
            raise HTTPException(status_code=400, detail="Text can't contain NUL (control) characters.")
    expected = request.session.get(CSRF_SESSION_KEY, "")
    sent = request.headers.get(CSRF_HEADER, "") or str(form.get(CSRF_FIELD, ""))
    if not expected or not hmac.compare_digest(expected, sent):
        raise HTTPException(status_code=403, detail="Form expired or invalid. Reload the page and try again.")


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: ASGIApp, https: bool) -> None:
        super().__init__(app)
        self.https = https

    async def dispatch(self, request: Request, call_next) -> Response:  # type: ignore[no-untyped-def]
        if "\x00" in unquote(request.url.path) or "\x00" in unquote(request.url.query):
            return PlainTextResponse("Bad request: the address contains a NUL character.", status_code=400)
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", CSP)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if not request.url.path.startswith("/static"):
            response.headers.setdefault("Cache-Control", "no-store")
        if self.https:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        return response
