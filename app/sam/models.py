"""The vendor register's history: one row per SAM.gov check of a vendor."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base

if TYPE_CHECKING:
    from app.models import User, Vendor


def _utcnow() -> datetime:
    return datetime.now(UTC)


class VendorCheck(Base):
    """One SAM.gov check of a vendor, with what it found and the evidence files it saved.

    The app only ever adds these rows; each check is also written to the audit history."""

    __tablename__ = "vendor_checks"

    id: Mapped[int] = mapped_column(primary_key=True)
    vendor_id: Mapped[int] = mapped_column(ForeignKey("vendors.id"), index=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    # Who asked for the check; empty for the daily re-check.
    checked_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    source: Mapped[str] = mapped_column(String(10))  # "live" (api.sam.gov) or "demo" (fictional data)
    result: Mapped[str] = mapped_column(String(10))  # Clear, Review or Flag
    reasons: Mapped[list] = mapped_column(JSON, default=list)
    # False when a lookup failed (network, rate limit, bad key): such a check does not count as checked.
    lookup_ok: Mapped[bool] = mapped_column(Boolean)
    legal_name: Mapped[str] = mapped_column(String(200), default="")
    uei: Mapped[str] = mapped_column(String(12), default="")
    cage: Mapped[str] = mapped_column(String(5), default="")
    registration_status: Mapped[str] = mapped_column(String(40), default="")
    expires_on: Mapped[date | None] = mapped_column(Date)
    exclusions: Mapped[str] = mapped_column(String(40), default="")
    reps_certs: Mapped[str] = mapped_column(String(40), default="")
    # [{"name": "entity.json", "key": <storage key>, "size": <bytes>, "sha256": <hex>}, ...]
    evidence: Mapped[list] = mapped_column(JSON, default=list)

    vendor: Mapped[Vendor] = relationship()
    checked_by: Mapped[User | None] = relationship()
