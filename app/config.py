"""Runtime settings, read from environment variables (prefix PT_).

Secrets (session key, OIDC client secret, database password, SMTP password) are never
committed. On the server they come from an env file readable only by the service account,
or from files mounted by the container runtime. See docs/runbooks/deploy-onprem.md.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

log = logging.getLogger("procurement.config")

DEVELOPMENT_TIMEZONE = "America/Chicago"  # the organization's zone (operator, 2026-12-10)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PT_", env_file=None, extra="ignore")

    # staging = a public test deployment (smoke-landing on Cloud Run): never the dev login, but it
    # may start before every secret exists. See _guards below and docker/entrypoint.sh.
    env: Literal["development", "test", "staging", "production"] = "development"
    database_url: str = "sqlite:///./procurement-dev.db"
    session_secret: str = Field(default="", repr=False)
    session_max_age_seconds: int = 8 * 60 * 60
    base_url: str = "http://localhost:8000"

    # Authentication. "oidc" = Microsoft Entra ID (GCC High authority by default).
    # "dev" = a pick-your-user login page for local development; refused in staging/production.
    # Unset: "oidc" in staging/production, "dev" otherwise (so images need no auth setting).
    auth_mode: Literal["oidc", "dev"] | None = None
    oidc_authority: str = ""  # e.g. https://login.microsoftonline.us/<tenant-id>/v2.0
    oidc_client_id: str = ""
    oidc_client_secret: str = Field(default="", repr=False)
    # Production signs in with Entra only. PT_REQUIRE_ENTRA=false, set in the server's deploy/.env by its
    # administrator (nothing in the app can change it), lets production use local accounts instead (never both).
    require_entra: bool = True
    # Local email + password accounts: development and staging, or production with PT_REQUIRE_ENTRA=false.
    # Can be on together with Entra sign-in. The first admin comes from
    # PT_LOCAL_ADMIN_EMAIL + the secret PT_LOCAL_ADMIN_PASSWORD at container start.
    local_auth: bool = False
    local_admin_email: str = ""
    local_admin_name: str = "Staging Admin"
    local_admin_password: str = Field(default="", repr=False)
    login_max_failures: int = 5
    login_lockout_minutes: int = 15
    # Entra app-role values that map to admin roles in this app.
    role_procurement_admin: str = "Procurement.Admin"
    role_finance_admin: str = "Finance.Admin"

    # Uploaded artifacts (quotes, invoices, screenshots).
    upload_dir: Path = Path("./uploads")
    upload_max_bytes: int = 25 * 1024 * 1024
    upload_allowed_extensions: str = ".pdf,.png,.jpg,.jpeg,.gif,.webp,.docx,.xlsx,.xls,.doc,.csv,.txt,.msg,.eml,.zip"

    # Email notifications (queued in the outbox table, sent by `python -m app.cli send-mail`).
    mail_backend: Literal["smtp", "log"] = "log"
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_starttls: bool = True
    smtp_username: str = ""
    smtp_password: str = Field(default="", repr=False)
    mail_from: str = "procurement-tracker@localhost"

    # Logging: "json" = one JSON object per line (easiest for a SIEM). See app/observability.py.
    log_format: Literal["text", "json"] = "text"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # Deep health check (/health/deep, Admin > Status, `cli health`).
    health_mail_max_age_minutes: int = 15  # queued email older than this = the mail sender is stuck
    health_min_free_mb: int = 500  # upload volume
    health_min_free_pct: int = 5

    # SAM.gov vendor checks (app/sam/register.py). The key comes from a user with a role in the company's
    # SAM.gov entity registration (1,000 requests a day). Without a key, checks are recorded by hand.
    sam_api_key: str = Field(default="", repr=False)
    sam_api_host: str = "api.sam.gov"  # api-alpha.sam.gov is SAM.gov's test system (needs an alpha key)
    sam_demo: bool = False  # answer from fictional data instead of SAM.gov (demos and staging only)
    # Pilot: a vendor marked excluded or with an expired registration can still be ordered from, with a
    # reason (audited). Set false at pilot exit to make those hard blocks again; Flag and Review keep the override.
    pilot_order_override: bool = True

    # The zone business dates are in (order, receipt and payment dates, fiscal years). Timestamps stay UTC.
    # Required in staging and production; development uses the organization's zone.
    timezone: str = ""

    @property
    def allowed_extensions(self) -> set[str]:
        return {e.strip().lower() for e in self.upload_allowed_extensions.split(",") if e.strip()}

    @property
    def oidc_configured(self) -> bool:
        return bool(self.oidc_authority and self.oidc_client_id and self.oidc_client_secret)

    @property
    def oidc_tenant_id(self) -> str:
        """The tenant this deployment signs in, taken from the authority URL; empty when it names none
        (a multi-tenant authority such as 'common'), in which case no token is accepted."""
        segment = urlparse(self.oidc_authority).path.strip("/").split("/")[0].lower()
        return "" if segment in ("", "common", "organizations", "consumers") else segment

    @property
    def local_admin_bootstrap(self) -> bool:
        return bool(self.local_auth and self.local_admin_email and self.local_admin_password)

    @property
    def secure_cookies(self) -> bool:
        """HTTPS-only cookies and HSTS. Staging and production are always served over HTTPS
        (Cloud Run and nginx terminate TLS), even before PT_BASE_URL is known."""
        return self.base_url.startswith("https://") or self.env in ("staging", "production")

    @model_validator(mode="after")
    def _guards(self) -> Settings:
        if self.auth_mode is None:
            self.auth_mode = "oidc" if self.env in ("staging", "production") else "dev"
        # Fail loudly at startup rather than run insecurely.
        if self.env == "staging":
            self._check_staging()
        if self.env == "production":
            problems = self._production_problems() + self._production_sign_in_problems()
            if problems:
                raise ValueError("Refusing to start: " + "; ".join(problems))
            if not self.require_entra:
                log.warning(
                    "Entra sign-in is not required (PT_REQUIRE_ENTRA=false): production signs in with local "
                    "accounts only, which have no multi-factor sign-in, and the admin knows each temporary "
                    "password until its owner changes it."
                )
        if not self.session_secret:
            # Development/test only: a fixed, obviously-insecure key.
            self.session_secret = "dev-only-insecure-session-secret-change-me!!"  # noqa: S105
        return self

    def _check_staging(self) -> None:
        problems = []
        if self.auth_mode != "oidc":
            problems.append("PT_AUTH_MODE must be 'oidc' in staging (dev login is unauthenticated)")
        if len(self.session_secret) < 32:
            problems.append(
                "PT_SESSION_SECRET must be at least 32 characters (the container entrypoint generates one when it is unset)"
            )
        if problems:
            raise ValueError("Refusing to start: " + "; ".join(problems))
        if not self.oidc_configured and not self.local_auth:
            log.warning(
                "No sign-in method is configured: set PT_LOCAL_AUTH=true (with PT_LOCAL_ADMIN_EMAIL and "
                "PT_LOCAL_ADMIN_PASSWORD) and/or the Entra settings (PT_OIDC_AUTHORITY, PT_OIDC_CLIENT_ID, "
                "PT_OIDC_CLIENT_SECRET). The app runs, but nobody can sign in."
            )
        elif not self.oidc_configured:
            log.info("Entra sign-in is not configured; local accounts only.")
        if not self.base_url.startswith("https://"):
            log.warning(
                "PT_BASE_URL is not set to this deployment's https:// URL; sign-in redirects and "
                "links in emails will be wrong until it is."
            )

    def _production_problems(self) -> list[str]:
        problems = []
        if self.auth_mode != "oidc":
            problems.append("PT_AUTH_MODE must be 'oidc' in production (dev login is unauthenticated)")
        if len(self.session_secret) < 32:
            problems.append("PT_SESSION_SECRET must be at least 32 characters")
        if not self.base_url.startswith("https://"):
            problems.append("PT_BASE_URL must be https:// in production")
        if self.database_url.startswith("sqlite"):
            problems.append("PT_DATABASE_URL must point at PostgreSQL in production")
        if self.sam_demo:
            problems.append("PT_SAM_DEMO answers vendor checks from fictional data; production checks SAM.gov")
        return problems

    def _production_sign_in_problems(self) -> list[str]:
        """Entra only, unless the server's settings say PT_REQUIRE_ENTRA=false: then local accounts only.
        Never both: an admin could give an Entra user's account a local password and sign in as them
        without Entra's multi-factor sign-in."""
        if not self.require_entra:
            problems = []
            if not self.local_auth:
                problems.append(
                    "PT_REQUIRE_ENTRA=false needs PT_LOCAL_AUTH=true (with PT_LOCAL_ADMIN_EMAIL and "
                    "PT_LOCAL_ADMIN_PASSWORD), or nobody can sign in"
                )
            if self.oidc_configured:
                problems.append(
                    "PT_REQUIRE_ENTRA=false means local accounts only: remove the Entra settings, or remove "
                    "PT_REQUIRE_ENTRA and PT_LOCAL_AUTH to sign in with Entra"
                )
            return problems
        problems = []
        if self.local_auth:
            problems.append("PT_LOCAL_AUTH is refused in production unless PT_REQUIRE_ENTRA=false is also set")
        if not self.oidc_configured:
            problems.append("PT_OIDC_AUTHORITY, PT_OIDC_CLIENT_ID and PT_OIDC_CLIENT_SECRET are required")
        return problems

    @model_validator(mode="after")
    def _business_timezone(self) -> Settings:
        if not self.timezone:
            if self.env in ("staging", "production"):
                raise ValueError(
                    "Refusing to start: PT_TIMEZONE is required (the zone business dates are in, e.g. America/Chicago)"
                )
            self.timezone = DEVELOPMENT_TIMEZONE
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise ValueError(
                f"Refusing to start: PT_TIMEZONE {self.timezone!r} is not a timezone name such as America/Chicago"
            ) from e
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
