"""Application factory: `uvicorn app.main:app`."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import DataError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from app import auth
from app.auth import LoginRequiredError, PasswordChangeRequiredError
from app.config import get_settings
from app.observability import AccessLogMiddleware, configure_logging
from app.security import SecurityHeadersMiddleware
from app.web import admin, requests
from app.web.common import render

STATIC = Path(__file__).resolve().parent / "static"


async def login_required_handler(request: Request, exc: Exception) -> Response:
    if request.headers.get("HX-Request"):
        return HTMLResponse("", headers={"HX-Redirect": "/login"}, status_code=401)
    return RedirectResponse("/login", status_code=303)


async def password_change_handler(request: Request, exc: Exception) -> Response:
    return RedirectResponse("/me/password", status_code=303)


async def out_of_range_handler(request: Request, exc: Exception) -> Response:
    """A number too big for the database (for example /requests/99999999999): a clear 400, not a crash."""
    return render(
        request,
        "error.html",
        400,
        user=None,
        status=400,
        detail="A number in this request is out of range. Check the address or the values you entered.",
    )


async def http_error_handler(request: Request, exc: Exception) -> Response:
    status = exc.status_code if isinstance(exc, StarletteHTTPException) else 500
    detail = exc.detail if isinstance(exc, StarletteHTTPException) else "Something went wrong."
    return render(request, "error.html", status, user=None, status=status, detail=detail)


# Routes that belong to no feature router.
misc = APIRouter()


@misc.get("/signed-out")
def signed_out(request: Request):  # type: ignore[no-untyped-def]
    return render(request, "signed_out.html", user=None)


# Two paths, same check. Cloud Run (staging) reserves URL paths ending in "z" and answers
# /healthz itself with 404, so smoke-landing uses /health; on-prem and the image's own
# HEALTHCHECK use /healthz.
@misc.get("/health")
@misc.get("/healthz")
def healthz() -> dict[str, str]:
    """Liveness for load balancers and smoke checks: no auth, no database, no external calls."""
    return {"status": "ok"}


@misc.get("/health/deep")
def health_deep() -> Response:
    """Readiness for monitors: database + migrations, mail queue, upload volume. Unauthenticated, so it
    returns only pass/fail per check (details are on Admin > Status). 503 when anything fails."""
    import json

    from app.db import SessionLocal
    from app.health import overall_ok, run_checks

    db = SessionLocal()
    try:
        checks = run_checks(db)
    finally:
        db.close()
    ok = overall_ok(checks)
    body = {"status": "ok" if ok else "degraded", "checks": {c.name: ("ok" if c.ok else "fail") for c in checks}}
    return Response(json.dumps(body), status_code=200 if ok else 503, media_type="application/json")


def create_app() -> FastAPI:
    s = get_settings()
    configure_logging(s.log_format, s.log_level)
    app = FastAPI(title="Procurement Tracker", docs_url=None, redoc_url=None, openapi_url=None)

    https = s.secure_cookies
    # Order matters: the last-added middleware runs first.
    app.add_middleware(SecurityHeadersMiddleware, https=https)
    app.add_middleware(AccessLogMiddleware)  # between the two: sees the session, so it can log the user
    app.add_middleware(
        SessionMiddleware,
        secret_key=s.session_secret,
        session_cookie="pt_session",
        max_age=s.session_max_age_seconds,
        same_site="lax",
        https_only=https,
    )
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    app.include_router(misc)
    app.include_router(auth.router)
    app.include_router(admin.router)
    app.include_router(requests.router)
    app.add_exception_handler(LoginRequiredError, login_required_handler)
    app.add_exception_handler(PasswordChangeRequiredError, password_change_handler)
    app.add_exception_handler(StarletteHTTPException, http_error_handler)
    app.add_exception_handler(DataError, out_of_range_handler)  # PostgreSQL: value out of range
    app.add_exception_handler(OverflowError, out_of_range_handler)  # SQLite: Python int too large
    return app


app = create_app()
