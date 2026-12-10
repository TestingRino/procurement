"""Data model.

A Purchase Request (PR) has line items, attachments, an approval chain of at most four
steps per round, and an append-only audit trail. Reference data (projects, accounts,
locations, approval groups, routing rules) is edited by admins in the app.
"""

from __future__ import annotations

import enum
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Table,
    Text,
    UniqueConstraint,
)
from sqlalchemy import true as sa_true
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base

MAX_APPROVERS = 4
MONEY = Numeric(14, 2)


def str_enum(cls: type[enum.Enum]) -> Enum:
    """Store the enum's readable value ('in_approval'), not its Python name, as plain VARCHAR."""
    return Enum(cls, native_enum=False, length=20, values_callable=lambda e: [m.value for m in e])


def utcnow() -> datetime:
    return datetime.now(UTC)


class CostType(enum.StrEnum):
    DIRECT = "direct"
    INDIRECT = "indirect"


class RequestStatus(enum.StrEnum):
    DRAFT = "draft"
    IN_APPROVAL = "in_approval"
    RETURNED = "returned"  # sent back to the requestor for changes
    REJECTED = "rejected"
    APPROVED = "approved"  # all approvals done; waiting for Procurement to order
    ORDERED = "ordered"
    RECEIVED = "received"
    CLOSED = "closed"
    CANCELLED = "cancelled"


STATUS_LABELS = {
    RequestStatus.DRAFT: "Draft",
    RequestStatus.IN_APPROVAL: "In approval",
    RequestStatus.RETURNED: "Returned for changes",
    RequestStatus.REJECTED: "Rejected",
    RequestStatus.APPROVED: "Approved – awaiting order",
    RequestStatus.ORDERED: "Ordered",
    RequestStatus.RECEIVED: "Received",
    RequestStatus.CLOSED: "Closed",
    RequestStatus.CANCELLED: "Cancelled",
}


class StepState(enum.StrEnum):
    WAITING = "waiting"  # earlier steps not done yet
    PENDING = "pending"  # this approver's turn
    UNASSIGNED = "unassigned"  # routing could not find an approver; an admin must assign one
    APPROVED = "approved"
    REJECTED = "rejected"
    RETURNED = "returned"
    SKIPPED = "skipped"  # by routing (self-approval, duplicate person) or by an admin, with a reason
    CANCELLED = "cancelled"  # round ended before this step was reached


OPEN_STEP_STATES = {StepState.WAITING, StepState.PENDING, StepState.UNASSIGNED}


class RouteKind(enum.StrEnum):
    PROJECT_LEAD = "project_lead"
    PROGRAM_LEAD = "program_lead"
    GROUP = "group"
    USER = "user"


class CompetitionType(enum.StrEnum):
    COMPETED = "competed"  # two or more quotes
    SOLE_SOURCE = "sole_source"  # only one source can meet the need; justification required
    BRAND_NAME = "brand_name"  # a specific brand is required; justification required
    EXISTING_AGREEMENT = "existing_agreement"  # buying under an existing contract / BPA / GSA schedule


COMPETITION_LABELS = {
    CompetitionType.COMPETED: "Competed (2+ quotes)",
    CompetitionType.SOLE_SOURCE: "Sole source",
    CompetitionType.BRAND_NAME: "Brand name only",
    CompetitionType.EXISTING_AGREEMENT: "Existing contract / BPA / GSA schedule",
}
NEEDS_JUSTIFICATION = {CompetitionType.SOLE_SOURCE, CompetitionType.BRAND_NAME}


class PaymentMethod(enum.StrEnum):
    INVOICE = "invoice"  # vendor invoices; Accounts Payable pays
    PCARD = "pcard"  # company purchase card


class InvoiceStatus(enum.StrEnum):
    RECEIVED = "received"
    PAID = "paid"
    DISPUTED = "disputed"


class BusinessSize(enum.StrEnum):
    LB = "LB"
    SB = "SB"
    SDB = "SDB"
    WOSB = "WOSB"
    HZ = "HZ"
    VO = "VO"
    SDVO = "SDVO"


group_members = Table(
    "group_members",
    Base.metadata,
    Column("group_id", ForeignKey("approval_groups.id", ondelete="CASCADE"), primary_key=True),
    Column("user_id", ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Entra object ID; bound on first sign-in. Admins may pre-create users by email.
    oid: Mapped[str | None] = mapped_column(String(64), unique=True)
    email: Mapped[str] = mapped_column(String(255), unique=True)
    display_name: Mapped[str] = mapped_column(String(255))
    # Comma-separated app roles copied from the sign-in token on each login.
    roles: Mapped[str] = mapped_column(String(255), default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Spending authority: this person may not approve requests above this amount (blank = no limit).
    approval_limit: Mapped[Decimal | None] = mapped_column(MONEY)
    # Out-of-office delegation: new and pending approvals go to the delegate until this date (inclusive).
    delegate_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    delegate_until: Mapped[date | None] = mapped_column(Date)

    # Local (non-SSO) sign-in, only where PT_LOCAL_AUTH is on. Never the password itself.
    password_hash: Mapped[str | None] = mapped_column(String(255))
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    delegate: Mapped[User | None] = relationship(remote_side="User.id", foreign_keys=[delegate_id])
    groups: Mapped[list[ApprovalGroup]] = relationship(secondary=group_members, back_populates="members")

    @property
    def role_set(self) -> set[str]:
        return {r for r in self.roles.split(",") if r}

    @property
    def is_procurement_admin(self) -> bool:
        return "procurement_admin" in self.role_set

    @property
    def is_finance_admin(self) -> bool:
        return "finance_admin" in self.role_set

    @property
    def is_admin(self) -> bool:
        return self.is_procurement_admin or self.is_finance_admin

    def active_delegate(self, today: date) -> User | None:
        d = self.delegate
        if d is not None and d.is_active and self.delegate_until is not None and self.delegate_until >= today:
            return d
        return None

    def can_approve_amount(self, amount: Decimal) -> bool:
        return self.approval_limit is None or amount <= self.approval_limit


class ApprovalGroup(Base):
    """A pool of people, any one of whom can approve a step (e.g. Finance, HR/Exec)."""

    __tablename__ = "approval_groups"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    members: Mapped[list[User]] = relationship(secondary=group_members, back_populates="groups")


class Project(Base):
    """A direct-charge project. Its leads drive routing for Direct requests."""

    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    program_name: Mapped[str] = mapped_column(String(200), default="")
    number: Mapped[str] = mapped_column(String(100), unique=True)
    project_lead_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    program_lead_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Contract details copied onto Direct requests so the buyer puts them on the PO.
    prime_contract: Mapped[str] = mapped_column(String(200), default="")
    dpas_rating: Mapped[str] = mapped_column(String(20), default="")  # e.g. DO-A7; blank = unrated
    flowdown_clauses: Mapped[str] = mapped_column(Text, default="")

    project_lead: Mapped[User | None] = relationship(foreign_keys=[project_lead_id])
    program_lead: Mapped[User | None] = relationship(foreign_keys=[program_lead_id])

    @property
    def label(self) -> str:
        return f"{self.name} – {self.number}"


class Account(Base):
    """A charge account. kind=indirect (G&A/OH pools) or direct (material, equipment, ...)."""

    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    cost_type: Mapped[CostType] = mapped_column(str_enum(CostType))
    name: Mapped[str] = mapped_column(String(200))
    number: Mapped[str] = mapped_column(String(100))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Purchases on this account are property that must be tagged (e.g. Accountable Assets, Direct Equipment).
    requires_asset_tag: Mapped[bool] = mapped_column(Boolean, default=False)

    __table_args__ = (UniqueConstraint("cost_type", "number", "name"),)

    @property
    def label(self) -> str:
        return f"{self.name} – {self.number}"


class Location(Base):
    __tablename__ = "locations"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    address: Mapped[str] = mapped_column(Text, default="")
    is_remote: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class PurchaseCategory(Base):
    """What is being bought. A category can require a review (e.g. IT / Security for software)."""

    __tablename__ = "purchase_categories"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    review_group_id: Mapped[int | None] = mapped_column(ForeignKey("approval_groups.id"))
    review_label: Mapped[str] = mapped_column(String(100), default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    review_group: Mapped[ApprovalGroup | None] = relationship()


class Vendor(Base):
    __tablename__ = "vendors"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    uei: Mapped[str] = mapped_column(String(12), default="")  # SAM Unique Entity ID
    cage: Mapped[str] = mapped_column(String(5), default="")
    # Size and socio-economic codes, e.g. "SB; WOSB" (from the vendor's Size and Socio form).
    business_size: Mapped[str] = mapped_column(String(60), default="")
    # SAM.gov registration expiration date (on the SAM Entity Information report).
    sam_expires_on: Mapped[date | None] = mapped_column(Date)
    # Date someone last confirmed in SAM.gov that the vendor is not excluded (debarred/suspended).
    sam_checked_on: Mapped[date | None] = mapped_column(Date)
    sam_excluded: Mapped[bool] = mapped_column(Boolean, default=False)
    # Latest automatic SAM.gov check (app/sam/register.py): "Clear", "Review" or "Flag" ("" = never run),
    # with its reasons one per line. The full history is in vendor_checks.
    sam_result: Mapped[str] = mapped_column(String(10), default="", server_default="")
    sam_reasons: Mapped[str] = mapped_column(Text, default="", server_default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class RouteRule(Base):
    """One step of the default approval chain for a cost type, in sequence order."""

    __tablename__ = "route_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    cost_type: Mapped[CostType] = mapped_column(str_enum(CostType))
    sequence: Mapped[int] = mapped_column(Integer)
    kind: Mapped[RouteKind] = mapped_column(str_enum(RouteKind))
    label: Mapped[str] = mapped_column(String(100))
    group_id: Mapped[int | None] = mapped_column(ForeignKey("approval_groups.id"))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))

    group: Mapped[ApprovalGroup | None] = relationship()
    user: Mapped[User | None] = relationship()

    __table_args__ = (UniqueConstraint("cost_type", "sequence"),)


class AppSetting(Base):
    """Single-row table of admin-editable settings."""

    __tablename__ = "app_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Requests whose total is ABOVE this amount get an extra approval step (if room under 4).
    threshold_amount: Mapped[Decimal | None] = mapped_column(MONEY)
    threshold_group_id: Mapped[int | None] = mapped_column(ForeignKey("approval_groups.id"))
    threshold_label: Mapped[str] = mapped_column(String(100), default="Executive (over threshold)")
    # PR numbers look like 001-27: sequence within the fiscal year, then 2-digit FY.
    fiscal_year_start_month: Mapped[int] = mapped_column(Integer, default=7)
    # Re-approval when the cost rises more than this percent above the approved amount.
    overrun_tolerance_pct: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("15"))
    # Approval reminders (business days a step has been waiting). 0 turns reminders/escalation off.
    reminder_after_days: Mapped[int] = mapped_column(Integer, default=2)
    reminder_repeat_days: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    reminder_max: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # 0 = no limit
    escalate_after_days: Mapped[int] = mapped_column(Integer, default=5)
    # Emails to the requestor (approvers, buyers and admins are always told when they must act).
    notify_on_submit: Mapped[bool] = mapped_column(Boolean, default=True, server_default=sa_true())
    notify_on_step: Mapped[bool] = mapped_column(Boolean, default=True, server_default=sa_true())
    # Procurement shared mailbox: told when a request is fully approved and when items are received.
    procurement_mailbox: Mapped[str] = mapped_column(String(255), default="", server_default="")
    # RFQ needed at or above these amounts unless a sole-source / brand-name justification was given.
    rfq_direct_threshold: Mapped[Decimal | None] = mapped_column(MONEY, default=Decimal("5000"), server_default="5000")
    rfq_indirect_threshold: Mapped[Decimal | None] = mapped_column(
        MONEY, default=Decimal("10000"), server_default="10000"
    )
    # PO number, PO form and Procurement Management review needed at or above this amount.
    po_threshold: Mapped[Decimal | None] = mapped_column(MONEY, default=Decimal("10000"), server_default="10000")
    po_review_group_id: Mapped[int | None] = mapped_column(ForeignKey("approval_groups.id"))
    # Above this amount the buyer must record a price-reasonableness note before ordering.
    price_analysis_threshold: Mapped[Decimal | None] = mapped_column(MONEY, default=Decimal("10000"))
    # A vendor's SAM.gov exclusion check must be at most this many days old when ordering.
    sam_check_max_age_days: Mapped[int] = mapped_column(Integer, default=30)
    # Automatic SAM.gov checks: registrations expiring within this many days get Review; the daily run
    # re-checks vendors whose last check is this many days old; at most this many checks a day (each
    # costs 2-3 of the API key's daily requests).
    sam_expiry_warn_days: Mapped[int] = mapped_column(Integer, default=30, server_default="30")
    sam_recheck_days: Mapped[int] = mapped_column(Integer, default=25, server_default="25")
    sam_daily_check_limit: Mapped[int] = mapped_column(Integer, default=300, server_default="300")

    threshold_group: Mapped[ApprovalGroup | None] = relationship(foreign_keys=[threshold_group_id])
    po_review_group: Mapped[ApprovalGroup | None] = relationship(foreign_keys=[po_review_group_id])


class PurchaseRequest(Base):
    __tablename__ = "purchase_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    pr_number: Mapped[str | None] = mapped_column(String(20), unique=True)
    title: Mapped[str] = mapped_column(String(200))
    requestor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    # Set when someone else entered the request on the requestor's behalf.
    submitted_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    status: Mapped[RequestStatus] = mapped_column(str_enum(RequestStatus), default=RequestStatus.DRAFT)
    cost_type: Mapped[CostType] = mapped_column(str_enum(CostType))
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"))
    account_id: Mapped[int | None] = mapped_column(ForeignKey("accounts.id"))
    location_id: Mapped[int | None] = mapped_column(ForeignKey("locations.id"))
    deliver_to_poc: Mapped[str] = mapped_column(String(200), default="")
    technical_poc: Mapped[str] = mapped_column(String(200), default="")
    is_services: Mapped[bool] = mapped_column(Boolean, default=False)
    shipping: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    sales_tax: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    special_instructions: Mapped[str] = mapped_column(Text, default="")
    need_by_date: Mapped[date | None] = mapped_column(Date)
    pop_start: Mapped[date | None] = mapped_column(Date)  # services: period of performance
    pop_end: Mapped[date | None] = mapped_column(Date)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("purchase_categories.id"))
    competition_type: Mapped[CompetitionType | None] = mapped_column(str_enum(CompetitionType))
    quotes_received: Mapped[int | None] = mapped_column(Integer)
    sole_source_justification: Mapped[str] = mapped_column(Text, default="")
    # Copied from the project at submission (Direct only); the buyer can correct them.
    prime_contract: Mapped[str] = mapped_column(String(200), default="")
    dpas_rating: Mapped[str] = mapped_column(String(20), default="")
    flowdown_clauses: Mapped[str] = mapped_column(Text, default="")

    approval_round: Mapped[int] = mapped_column(Integer, default=0)
    # The amount approvals cover. Set when a round is approved (or when a first round starts).
    approved_basis_total: Mapped[Decimal | None] = mapped_column(MONEY)
    # The amount the current approval round is being asked to approve.
    round_basis_total: Mapped[Decimal | None] = mapped_column(MONEY)
    # Set when the request came from the old PR Log or an Excel PR form (file name).
    imported_from: Mapped[str] = mapped_column(String(200), default="")
    # During a re-approval of an overrun after approval, the status to return to once approved.
    resume_status: Mapped[RequestStatus | None] = mapped_column(str_enum(RequestStatus))

    # Procurement fields (the old PR Log columns).
    po_number: Mapped[str] = mapped_column(String(100), default="")
    final_order_amount: Mapped[Decimal | None] = mapped_column(MONEY)
    vendor: Mapped[str] = mapped_column(String(200), default="")
    business_size: Mapped[str] = mapped_column(String(60), default="")
    order_method: Mapped[str] = mapped_column(String(100), default="")
    confirmation_number: Mapped[str] = mapped_column(String(100), default="")
    received_dates: Mapped[str] = mapped_column(String(200), default="")
    buyer_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    vendor_id: Mapped[int | None] = mapped_column(ForeignKey("vendors.id"))
    payment_method: Mapped[PaymentMethod | None] = mapped_column(str_enum(PaymentMethod))
    price_reasonableness: Mapped[str] = mapped_column(Text, default="")
    flowdowns_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    # Procurement steps after approval (HR procurement procedure steps 6-15).
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # Rep assigned the PR number
    rfq_number: Mapped[str] = mapped_column(String(20), default="", server_default="")
    rfq_issued_on: Mapped[date | None] = mapped_column(Date)
    rfq_due_on: Mapped[date | None] = mapped_column(Date)
    # The Technical Lead who confirmed the selected bidder, and when.
    selection_confirmed_by: Mapped[str] = mapped_column(String(200), default="", server_default="")
    selection_confirmed_on: Mapped[date | None] = mapped_column(Date)
    # Draft PO review by Procurement Management, then sent to and executed by the vendor.
    po_review_state: Mapped[str] = mapped_column(
        String(20), default="", server_default=""
    )  # ""|pending|approved|returned
    po_prepared_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    po_reviewed_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    po_reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    po_review_comment: Mapped[str] = mapped_column(Text, default="", server_default="")
    po_sent_on: Mapped[date | None] = mapped_column(Date)
    po_executed_on: Mapped[date | None] = mapped_column(Date)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ordered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    requestor: Mapped[User] = relationship(foreign_keys=[requestor_id])
    submitted_by: Mapped[User | None] = relationship(foreign_keys=[submitted_by_id])
    category: Mapped[PurchaseCategory | None] = relationship()
    vendor_record: Mapped[Vendor | None] = relationship()
    receipts: Mapped[list[Receipt]] = relationship(back_populates="request", order_by="Receipt.id")
    invoices: Mapped[list[Invoice]] = relationship(back_populates="request", order_by="Invoice.id")
    assets: Mapped[list[Asset]] = relationship(back_populates="request", order_by="Asset.id")
    buyer: Mapped[User | None] = relationship(foreign_keys=[buyer_id])
    po_prepared_by: Mapped[User | None] = relationship(foreign_keys=[po_prepared_by_id])
    po_reviewed_by: Mapped[User | None] = relationship(foreign_keys=[po_reviewed_by_id])
    quotes: Mapped[list[Quote]] = relationship(
        back_populates="request", order_by="Quote.id", cascade="all, delete-orphan"
    )
    project: Mapped[Project | None] = relationship()
    account: Mapped[Account | None] = relationship()
    location: Mapped[Location | None] = relationship()
    lines: Mapped[list[LineItem]] = relationship(
        back_populates="request", cascade="all, delete-orphan", order_by="LineItem.position"
    )
    steps: Mapped[list[ApprovalStep]] = relationship(
        back_populates="request",
        cascade="all, delete-orphan",
        order_by="(ApprovalStep.round, ApprovalStep.sequence)",
    )
    attachments: Mapped[list[Attachment]] = relationship(back_populates="request", order_by="Attachment.uploaded_at")
    notes: Mapped[list[Note]] = relationship(back_populates="request", order_by="Note.created_at")
    events: Mapped[list[AuditEvent]] = relationship(back_populates="request", order_by="AuditEvent.at")

    @property
    def subtotal(self) -> Decimal:
        return sum((li.line_total for li in self.lines), Decimal("0.00"))

    @property
    def total(self) -> Decimal:
        return self.subtotal + (self.shipping or Decimal("0")) + (self.sales_tax or Decimal("0"))

    @property
    def invoiced_total(self) -> Decimal:
        return sum((i.amount for i in self.invoices), Decimal("0.00"))

    @property
    def approval_amount(self) -> Decimal:
        """The amount approvals must cover: the highest of the request total, the final order
        amount and the net invoiced amount."""
        amounts = [self.total, self.invoiced_total]
        if self.final_order_amount is not None:
            amounts.append(self.final_order_amount)
        return max(amounts)

    @property
    def order_difference(self) -> Decimal | None:
        if self.final_order_amount is None:
            return None
        return self.final_order_amount - self.total

    @property
    def current_steps(self) -> list[ApprovalStep]:
        return [s for s in self.steps if s.round == self.approval_round]

    @property
    def approver_steps(self) -> list[ApprovalStep]:
        """Steps that count toward the 4-approver limit (category reviews do not)."""
        return [s for s in self.current_steps if not s.is_review]

    def is_party(self, user: User) -> bool:
        """The requestor, or whoever entered the request for them."""
        if user.id is not None and user.id in (self.requestor_id, self.submitted_by_id):
            return True
        return user is self.requestor or user is self.submitted_by

    @property
    def requires_assets(self) -> bool:
        return bool(self.account and self.account.requires_asset_tag)

    @property
    def ref(self) -> str:
        """'PR 012-27' once Procurement has assigned the PR number, else 'Request #45'."""
        return f"PR {self.pr_number}" if self.pr_number else f"Request #{self.id}"

    @property
    def short_ref(self) -> str:
        return self.pr_number or f"#{self.id}"

    @property
    def status_label(self) -> str:
        label = STATUS_LABELS[self.status]
        if self.status == RequestStatus.IN_APPROVAL and self.resume_status is not None:
            return "Re-approval (cost increase)"
        if self.status == RequestStatus.ORDERED and any(r.quantity for r in self.receipts):
            return "Ordered – partly received"
        return label

    @property
    def charge_label(self) -> str:
        parts = []
        if self.project:
            parts.append(self.project.label)
        if self.account:
            parts.append(self.account.label)
        return " / ".join(parts)


class LineItem(Base):
    __tablename__ = "line_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("purchase_requests.id", ondelete="CASCADE"))
    position: Mapped[int] = mapped_column(Integer)
    description: Mapped[str] = mapped_column(Text)
    part_number: Mapped[str] = mapped_column(String(200), default="")
    vendor: Mapped[str] = mapped_column(String(200), default="")
    quantity: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    unit_of_measure: Mapped[str] = mapped_column(String(20), default="EA")
    unit_price: Mapped[Decimal] = mapped_column(MONEY)
    url: Mapped[str] = mapped_column(String(2000), default="")
    notes: Mapped[str] = mapped_column(Text, default="")

    request: Mapped[PurchaseRequest] = relationship(back_populates="lines")
    receipts: Mapped[list[Receipt]] = relationship(back_populates="line")

    @property
    def line_total(self) -> Decimal:
        return (self.quantity * self.unit_price).quantize(Decimal("0.01"))

    @property
    def received_quantity(self) -> Decimal:
        return sum((r.quantity for r in self.receipts), Decimal("0"))

    @property
    def fully_received(self) -> bool:
        return self.received_quantity >= self.quantity


class ApprovalStep(Base):
    __tablename__ = "approval_steps"

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("purchase_requests.id", ondelete="CASCADE"))
    round: Mapped[int] = mapped_column(Integer)
    sequence: Mapped[int] = mapped_column(Integer)
    label: Mapped[str] = mapped_column(String(100))
    kind: Mapped[RouteKind] = mapped_column(str_enum(RouteKind))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    group_id: Mapped[int | None] = mapped_column(ForeignKey("approval_groups.id"))
    state: Mapped[StepState] = mapped_column(str_enum(StepState))
    decided_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    comment: Mapped[str] = mapped_column(Text, default="")
    # Category reviews (e.g. IT / Security) run first and don't count toward the 4 approvers.
    is_review: Mapped[bool] = mapped_column(Boolean, default=False)
    pending_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reminders_sent: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    escalated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # An admin who re-routes a step may not then decide it (separation of duties).
    rerouted_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))

    request: Mapped[PurchaseRequest] = relationship(back_populates="steps")
    user: Mapped[User | None] = relationship(foreign_keys=[user_id])
    group: Mapped[ApprovalGroup | None] = relationship()
    decided_by: Mapped[User | None] = relationship(foreign_keys=[decided_by_id])

    __table_args__ = (UniqueConstraint("request_id", "round", "sequence"),)

    @property
    def assignee_label(self) -> str:
        if self.user:
            return self.user.display_name
        if self.group:
            return f"{self.group.name} (any member)"
        return "— needs an approver —"


class Attachment(Base):
    __tablename__ = "attachments"

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("purchase_requests.id", ondelete="CASCADE"))
    line_item_id: Mapped[int | None] = mapped_column(ForeignKey("line_items.id", ondelete="SET NULL"))
    category: Mapped[str] = mapped_column(String(50))
    filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(100))
    size_bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    storage_key: Mapped[str] = mapped_column(String(100), unique=True)
    uploaded_by_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Soft delete only: evidence is never physically removed through the app.
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    removed_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    removed_reason: Mapped[str] = mapped_column(Text, default="")

    request: Mapped[PurchaseRequest] = relationship(back_populates="attachments")
    uploaded_by: Mapped[User] = relationship(foreign_keys=[uploaded_by_id])


ATTACHMENT_CATEGORIES = [
    "Excel PR form",
    "Quote",
    "Photo",
    "Screenshot / spec",
    "Sole-source justification",
    "Statement of work",
    "SAM entity report",
    "SAM exclusions report",
    "Size and socio form",
    "Vendor profile form",
    "W-9",
    "RFQ",
    "Summary of quotes",
    "Price analysis",
    "Purchase order",
    "Executed PO",
    "Invoice",
    "Receipt / packing slip",
    "Approval / COR",
    "Other",
]
# Vendor due diligence (HR step 8): required for every order from a vendor.
VETTING_CATEGORIES = ["SAM entity report", "SAM exclusions report", "Size and socio form"]
# Asked of vendors Stellar hasn't bought from before.
NEW_VENDOR_CATEGORIES = ["Vendor profile form", "W-9"]
# Files that satisfy a pre-order or closeout check. Only a Procurement Rep (a procurement admin who
# isn't the requestor) may attach these, so the requestor can't tick the checklist with a junk file.
PROCUREMENT_ONLY_CATEGORIES = [
    *VETTING_CATEGORIES,
    *NEW_VENDOR_CATEGORIES,
    "RFQ",
    "Summary of quotes",
    "Price analysis",
    "Purchase order",
    "Executed PO",
    "Invoice",
]


def may_upload_category(user: User, req: PurchaseRequest, category: str) -> bool:
    """Whether `user` may attach a file of this category to `req`."""
    if category not in PROCUREMENT_ONLY_CATEGORIES:
        return True
    return user.is_procurement_admin and not req.is_party(user)


PO_CATEGORY = "Purchase order"
PHOTO_CATEGORY = "Photo"


class Receipt(Base):
    """The requestor confirms what arrived (or that services were performed). Negative = returned."""

    __tablename__ = "receipts"

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("purchase_requests.id", ondelete="CASCADE"))
    line_item_id: Mapped[int] = mapped_column(ForeignKey("line_items.id"))
    quantity: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    received_on: Mapped[date] = mapped_column(Date)
    note: Mapped[str] = mapped_column(Text, default="")
    recorded_by_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    # Filled when an admin records receipt for the requestor (e.g. they have left the company).
    on_behalf_reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    request: Mapped[PurchaseRequest] = relationship(back_populates="receipts")
    line: Mapped[LineItem] = relationship(back_populates="receipts")
    recorded_by: Mapped[User] = relationship()


class Invoice(Base):
    """A vendor invoice or card charge. A negative amount is a credit memo / refund."""

    __tablename__ = "invoices"

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("purchase_requests.id", ondelete="CASCADE"))
    invoice_number: Mapped[str] = mapped_column(String(100))
    invoice_date: Mapped[date] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(MONEY)
    status: Mapped[InvoiceStatus] = mapped_column(str_enum(InvoiceStatus), default=InvoiceStatus.RECEIVED)
    paid_on: Mapped[date | None] = mapped_column(Date)
    payment_reference: Mapped[str] = mapped_column(String(100), default="")
    note: Mapped[str] = mapped_column(Text, default="")
    recorded_by_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    request: Mapped[PurchaseRequest] = relationship(back_populates="invoices")
    recorded_by: Mapped[User] = relationship()


class Asset(Base):
    """A tagged item of property bought on this request."""

    __tablename__ = "assets"

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("purchase_requests.id", ondelete="CASCADE"))
    line_item_id: Mapped[int | None] = mapped_column(ForeignKey("line_items.id", ondelete="SET NULL"))
    description: Mapped[str] = mapped_column(String(300))
    serial_number: Mapped[str] = mapped_column(String(100), default="")
    tag_number: Mapped[str] = mapped_column(String(100))
    location: Mapped[str] = mapped_column(String(200), default="")
    is_government_property: Mapped[bool] = mapped_column(Boolean, default=False)
    recorded_by_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    request: Mapped[PurchaseRequest] = relationship(back_populates="assets")
    recorded_by: Mapped[User] = relationship()


class Note(Base):
    """Free-text status note, e.g. '9/1: resolving credit limit with vendor'."""

    __tablename__ = "notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("purchase_requests.id", ondelete="CASCADE"))
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    request: Mapped[PurchaseRequest] = relationship(back_populates="notes")
    author: Mapped[User] = relationship()


class AuditEvent(Base):
    """Append-only history. The app never updates or deletes these rows."""

    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int | None] = mapped_column(ForeignKey("purchase_requests.id"))
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    action: Mapped[str] = mapped_column(String(50))
    summary: Mapped[str] = mapped_column(Text, default="")
    details: Mapped[dict] = mapped_column(JSON, default=dict)

    request: Mapped[PurchaseRequest | None] = relationship(back_populates="events")
    actor: Mapped[User | None] = relationship()


class OutboxMessage(Base):
    """Email queued in the same transaction as the change that caused it."""

    __tablename__ = "outbox"

    id: Mapped[int] = mapped_column(primary_key=True)
    to_addr: Mapped[str] = mapped_column(String(255))
    subject: Mapped[str] = mapped_column(String(255))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str] = mapped_column(Text, default="")


class Quote(Base):
    """A vendor quote received for an RFQ (the Summary of Quotes)."""

    __tablename__ = "quotes"

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("purchase_requests.id", ondelete="CASCADE"))
    vendor_name: Mapped[str] = mapped_column(String(200))
    amount: Mapped[Decimal] = mapped_column(MONEY)
    received_on: Mapped[date | None] = mapped_column(Date)
    notes: Mapped[str] = mapped_column(Text, default="")
    selected: Mapped[bool] = mapped_column(Boolean, default=False)
    recorded_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    request: Mapped[PurchaseRequest] = relationship(back_populates="quotes")


class NumberCounter(Base):
    """Next RFQ / PO sequence per fiscal year (numbers look like 2027-002)."""

    __tablename__ = "number_counters"

    kind: Mapped[str] = mapped_column(String(10), primary_key=True)  # "rfq" or "po"
    fiscal_year: Mapped[int] = mapped_column(Integer, primary_key=True)
    next_value: Mapped[int] = mapped_column(Integer, default=1)


class PrCounter(Base):
    """Next PR sequence number per fiscal year."""

    __tablename__ = "pr_counters"

    fiscal_year: Mapped[int] = mapped_column(Integer, primary_key=True)
    next_value: Mapped[int] = mapped_column(Integer, default=1)


def _request_loading() -> tuple:
    from sqlalchemy.orm import selectinload

    return (
        selectinload(PurchaseRequest.requestor),
        selectinload(PurchaseRequest.project),
        selectinload(PurchaseRequest.account),
        selectinload(PurchaseRequest.category),
        selectinload(PurchaseRequest.lines).selectinload(LineItem.receipts),
        selectinload(PurchaseRequest.invoices),
    )


def list_loading() -> tuple:
    """Eager loading for a page of requests: everything the list table and the reports show, in a handful
    of queries instead of several per row (a page of 50 used to cost ~120 queries)."""
    from sqlalchemy.orm import selectinload

    return (
        *_request_loading(),
        selectinload(PurchaseRequest.steps).options(selectinload(ApprovalStep.user), selectinload(ApprovalStep.group)),
    )


def full_loading() -> tuple:
    """Eager loading for the PR Tracker and the exports, which also read the buyer, vendor, quotes, files,
    notes, receipts and approvers of every request. (The steps are loaded ONCE with all their sub-loads:
    naming the same relationship twice makes the later option replace the earlier.)"""
    from sqlalchemy.orm import selectinload

    return (
        *_request_loading(),
        selectinload(PurchaseRequest.steps).options(
            selectinload(ApprovalStep.user), selectinload(ApprovalStep.group), selectinload(ApprovalStep.decided_by)
        ),
        selectinload(PurchaseRequest.buyer),
        selectinload(PurchaseRequest.vendor_record),
        selectinload(PurchaseRequest.quotes),
        selectinload(PurchaseRequest.attachments),
        selectinload(PurchaseRequest.notes),
        selectinload(PurchaseRequest.submitted_by),
        selectinload(PurchaseRequest.receipts).options(selectinload(Receipt.recorded_by)),
        selectinload(PurchaseRequest.po_reviewed_by),
        selectinload(PurchaseRequest.po_prepared_by),
    )


# Tables defined beside the code that owns them; imported here so every caller of app.models sees them.
from app.sam.models import VendorCheck  # noqa: E402, F401
