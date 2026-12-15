"""Approval workflow: who approves, in what order, and what each action does.

All state changes go through this module (approvals) or app/purchasing/ (ordering,
receiving, invoices, closeout) so that every change is audited and every notification is
queued in the same database transaction. Callers commit.

Rules (see docs/WORKFLOW.md for the plain-language version):
- A request has at most MAX_APPROVERS (4) approval steps per round. A category review
  (e.g. IT / Security for software) runs first and does not count toward the 4.
- Steps are built from RouteRule rows for the request's cost type, plus one extra step
  when the amount is above the configured threshold.
- Nobody approves their own request (requestor or the person who entered it), one person
  decides at most one step per round, and nobody approves above their spending limit.
- Admins can't use admin powers on their own requests, can't route a step to themselves,
  and can't decide a step they re-routed.
- Reject ends the request. Return sends it back to the requestor; resubmitting starts a new round.
- If the cost later rises more than the tolerance (15% by default) above the approved amount,
  approvals run again. After approval the request returns to where it was (approved/ordered/received).
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.fmt import qty
from app.models import (
    MAX_APPROVERS,
    NEEDS_JUSTIFICATION,
    OPEN_STEP_STATES,
    ApprovalGroup,
    ApprovalStep,
    AppSetting,
    AuditEvent,
    CompetitionType,
    CostType,
    OutboxMessage,
    PrCounter,
    PurchaseCategory,
    PurchaseRequest,
    RequestStatus,
    RouteKind,
    RouteRule,
    StepState,
    User,
)
from app.observability import queue_audit_log

log = logging.getLogger("procurement.workflow")


class WorkflowError(Exception):
    """A user-facing error: the message says what to do next."""


def now() -> datetime:
    return datetime.now(UTC)


def local_date(when: datetime) -> date:
    """The business date of a timestamp: its date in PT_TIMEZONE. Timestamps are stored in UTC; SQLite returns
    them without a zone, which still means UTC."""
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.astimezone(ZoneInfo(get_settings().timezone)).date()


def today() -> date:
    """Today's business date (REQ-015), not the UTC date: work recorded in the evening is dated that day."""
    return local_date(now())


# --------------------------------------------------------------------------- helpers


def audit(
    db: Session,
    req: PurchaseRequest | None,
    actor: User | None,
    action: str,
    summary: str,
    **details: object,
) -> None:
    queue_audit_log(db, action, actor, req.id if req is not None else None, summary)  # logged once committed
    db.add(
        AuditEvent(
            request=req,
            actor_id=actor.id if actor else None,
            action=action,
            summary=summary,
            details={k: _jsonable(v) for k, v in details.items()},
        )
    )


def _jsonable(v: object) -> object:
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, datetime | date):
        return v.isoformat()
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, list | tuple):
        return [_jsonable(x) for x in v]
    return v


def request_url(req: PurchaseRequest) -> str:
    return f"{get_settings().base_url.rstrip('/')}/requests/{req.id}"


def _one_line(text: str, limit: int) -> str:
    """Collapse line breaks and runs of spaces: titles and labels are user input, and a line break
    in an email header is refused by the mail library (and would otherwise be a header-injection risk)."""
    return " ".join(str(text).split())[:limit]


def _plausible_address(addr: str) -> bool:
    return "@" in addr and not any(c in addr for c in '\r\n\t ,;<>"') and len(addr) <= 255


def queue_mail(db: Session, to: list[str] | set[str], subject: str, body: str) -> None:
    subject = _one_line(subject, 250)
    for addr in sorted({a.strip() for a in to if a}):
        if not _plausible_address(addr):
            log.warning("not queuing mail to an invalid address: %r", addr[:80])
            continue
        db.add(OutboxMessage(to_addr=addr, subject=subject, body=body))


def party_emails(req: PurchaseRequest) -> list[str]:
    """The requestor, plus whoever entered the request for them."""
    out = [req.requestor.email]
    if req.submitted_by is not None:
        out.append(req.submitted_by.email)
    return out


def get_app_settings(db: Session) -> AppSetting:
    """The single settings row. Held for the life of the session: the session's own cache only keeps
    weak references, so without this every call (a request list calls it several times per row) was
    another database query."""
    s = db.info.get("app_settings")
    if s is None or s not in db:
        s = db.get(AppSetting, 1)
        if s is None:
            s = AppSetting(id=1)
            db.add(s)
            db.flush()
        db.info["app_settings"] = s
    return s


def admins(db: Session) -> list[User]:
    users = db.scalars(select(User).where(User.is_active.is_(True))).all()
    return [u for u in users if u.is_admin]


def _ref(req: PurchaseRequest) -> str:
    """The PR number once Procurement has assigned it; until then the request's own number."""
    return f"PR {req.pr_number}" if req.pr_number else f"Request #{req.id}"


def procurement_emails(db: Session) -> list[str]:
    """The Procurement shared mailbox if set (e.g. pr@...), otherwise every procurement admin."""
    box = get_app_settings(db).procurement_mailbox.strip()
    return [box] if box else [u.email for u in admins(db) if u.is_procurement_admin]


def money(v: Decimal) -> str:
    return f"${v:,.2f}"


# --------------------------------------------------------------------------- PR numbers


def fiscal_year(when: datetime | date, start_month: int) -> int:
    """FY named for the calendar year it ends in. Start month 7: July 2026 -> FY 2027."""
    if isinstance(when, datetime):
        when = local_date(when)
    if start_month == 1:
        return when.year
    return when.year + 1 if when.month >= start_month else when.year


def next_pr_number(db: Session, when: datetime) -> str:
    fy = fiscal_year(when, get_app_settings(db).fiscal_year_start_month)
    counter = db.execute(select(PrCounter).where(PrCounter.fiscal_year == fy).with_for_update()).scalar_one_or_none()
    if counter is None:
        counter = PrCounter(fiscal_year=fy, next_value=1)
        db.add(counter)
    value = counter.next_value
    counter.next_value = value + 1
    db.flush()
    return f"{value:03d}-{fy % 100:02d}"


# --------------------------------------------------------------------------- validation


def validate_for_submit(db: Session, req: PurchaseRequest, *, check_dates: bool = True) -> list[str]:
    """Everything a request needs before approvals can start. check_dates=False for admin edits
    of requests already in flight (a need-by date may legitimately be in the past by then)."""
    problems = []
    if not req.lines:
        problems.append("Add at least one line item.")
    for li in req.lines:
        if li.quantity <= 0:
            problems.append(f"Line {li.position}: quantity must be more than zero.")
        if li.unit_price < 0:
            problems.append(f"Line {li.position}: unit price cannot be negative.")
        if not (li.unit_of_measure or "").strip():
            problems.append(f"Line {li.position}: unit of measure is required (EA, BX, HR, LOT...).")
    if req.cost_type == CostType.DIRECT:
        if req.project is None:
            problems.append("Direct requests need a Project.")
        if req.account is None or req.account.cost_type != CostType.DIRECT:
            problems.append("Direct requests need a Direct account.")
    else:
        if req.account is None or req.account.cost_type != CostType.INDIRECT:
            problems.append("Indirect requests need an Indirect account.")
        if req.project is not None:
            problems.append("Indirect requests must not have a Project; clear it or switch to Direct.")
    if not req.is_services and req.location is None:
        problems.append("Choose a Deliver-to location (or mark the request as services).")
    if req.location is not None and req.location.is_remote and not req.special_instructions.strip():
        problems.append("Remote delivery: put the shipping address in Special Instructions.")
    if req.need_by_date is None:
        problems.append("Enter the date you need this by.")
    elif check_dates and req.need_by_date < today():
        problems.append("The need-by date is in the past.")
    if req.is_services:
        if req.pop_start is None or req.pop_end is None:
            problems.append("Services: enter the period of performance (start and end dates).")
        elif req.pop_end < req.pop_start:
            problems.append("Services: the period of performance ends before it starts.")
    has_categories = db.scalar(select(PurchaseCategory.id).where(PurchaseCategory.is_active.is_(True)).limit(1))
    if has_categories and req.category is None:
        problems.append("Choose what kind of purchase this is (category).")
    if req.competition_type is None:
        problems.append("Say how the vendor was chosen (competed, sole source, brand name, or existing contract).")
    elif req.competition_type in NEEDS_JUSTIFICATION and len(req.sole_source_justification.strip()) < 20:
        problems.append(
            "Explain why only this vendor or brand can meet the need (sole-source / brand-name justification)."
        )
    elif req.competition_type == CompetitionType.COMPETED and (req.quotes_received or 0) < 2:
        problems.append("Competed purchases need at least 2 quotes; enter how many you got and attach them.")
    return problems


def po_review_warning(db: Session) -> str:
    """Shown on the Routing page (not a blocking problem: a new install has no members yet)."""
    g = get_app_settings(db).po_review_group
    if g is None:
        return ""
    n = sum(1 for u in g.members if u.is_active and u.is_procurement_admin)
    if n >= 2:
        return ""
    return (
        f"Draft POs are reviewed by '{g.name}', which has {n} active procurement admin(s). It needs at "
        "least two, because the Rep who prepared a PO can't review it. Add members under Groups."
    )


def validate_rules(db: Session) -> list[str]:
    """Configuration check used by the admin screens and before building a chain."""
    problems = []
    s = get_app_settings(db)
    extra = 1 if (s.threshold_amount is not None and s.threshold_group_id) else 0
    for ct in CostType:
        n = len(db.scalars(select(RouteRule).where(RouteRule.cost_type == ct)).all())
        if n == 0:
            problems.append(f"No routing rules for {ct.value} requests.")
        if n + extra > MAX_APPROVERS:
            problems.append(
                f"{ct.value.title()} routing has {n} steps plus the threshold step; the limit is "
                f"{MAX_APPROVERS}. Remove a rule or the threshold."
            )
    return problems


# --------------------------------------------------------------------------- chain building


def eligible_group_members(group: ApprovalGroup, req: PurchaseRequest) -> list[User]:
    amount = req.approval_amount
    return [u for u in group.members if u.is_active and not req.is_party(u) and u.can_approve_amount(amount)]


def _delegated(user: User | None) -> tuple[User | None, str]:
    if user is None:
        return None, ""
    d = user.active_delegate(today())
    if d is not None:
        return d, f"Delegated by {user.display_name} (out of office until {user.delegate_until})."
    return user, ""


def _check_user_step(
    step: ApprovalStep, user: User | None, req: PurchaseRequest, label: str, seen: dict[int, int]
) -> None:
    user, note = _delegated(user)
    step.user = user
    amount = req.approval_amount
    if user is None or not user.is_active:
        step.state = StepState.UNASSIGNED
        what = req.project.label if req.project else "this request"
        step.comment = f"No active {label} is set for {what}. An admin must assign one."
    elif req.is_party(user):
        # Never skip: a request must not be approved without an independent approver.
        step.state = StepState.UNASSIGNED
        step.comment = f"The {label} is the requestor (no self-approval). An admin must assign someone else to approve."
    elif user.id in seen:
        step.state = StepState.SKIPPED
        step.comment = f"Skipped: same person as step {seen[user.id]} (one approval per person)."
    elif not user.can_approve_amount(amount):
        step.state = StepState.UNASSIGNED
        step.comment = (
            f"{money(amount)} is over {user.display_name}'s approval limit ({money(user.approval_limit)}). "
            "An admin must assign someone with authority."
        )
    else:
        seen[user.id] = step.sequence
        step.comment = note


def build_chain(db: Session, req: PurchaseRequest, choices: dict[int, int] | None = None) -> list[ApprovalStep]:
    """Create the steps for a new round from the routing rules. Does not activate them.

    `choices` maps a step's position in the chain to the person the requestor picked for a group
    step (HR step 2: the employee assigns the approvers). Routing still decides which roles must
    approve; the requestor only picks who in each group. Without a choice, any eligible member can
    decide."""
    choices = choices or {}
    rules = db.scalars(select(RouteRule).where(RouteRule.cost_type == req.cost_type).order_by(RouteRule.sequence)).all()
    if not rules:
        raise WorkflowError(
            f"No approval routing is configured for {req.cost_type.value} requests. "
            "Ask Procurement or Finance to set it up under Admin → Routing."
        )
    amount = req.approval_amount
    plan: list[dict] = [{"kind": r.kind, "label": r.label, "rule": r} for r in rules]
    s = get_app_settings(db)
    if s.threshold_amount is not None and s.threshold_group_id and amount > s.threshold_amount:
        plan.append({"kind": RouteKind.GROUP, "label": s.threshold_label, "group": s.threshold_group})
    if len(plan) > MAX_APPROVERS:
        raise WorkflowError(
            f"Routing would need {len(plan)} approvers; the limit is {MAX_APPROVERS}. "
            "Ask an admin to fix Admin → Routing."
        )
    cat = req.category
    if cat is not None and cat.is_active and cat.review_group is not None:
        plan.insert(
            0,
            {
                "kind": RouteKind.GROUP,
                "label": cat.review_label or f"{cat.name} review",
                "group": cat.review_group,
                "review": True,
            },
        )

    steps: list[ApprovalStep] = []
    seen: dict[int, int] = {}  # user id -> sequence of the step they already hold
    seq = 0
    for pos, p in enumerate(plan):
        is_review = p.get("review", False)
        if not is_review:
            seq += 1
        rule: RouteRule | None = p.get("rule")
        kind: RouteKind = p["kind"]
        step = ApprovalStep(
            round=req.approval_round,
            sequence=0 if is_review else seq,
            label=p["label"],
            kind=kind,
            state=StepState.WAITING,
            is_review=is_review,
        )
        if kind == RouteKind.GROUP:
            group = rule.group if rule is not None else p.get("group")
            step.group = group
            if group is None or not group.is_active or not eligible_group_members(group, req):
                step.state = StepState.UNASSIGNED
                step.comment = (
                    f"Group '{group.name if group else '?'}' has no one who can approve this request "
                    f"(other than the requestor, and within their approval limit for {money(amount)}). "
                    "An admin must assign an approver."
                )
            elif pos in choices:
                chosen = next((u for u in eligible_group_members(group, req) if u.id == choices[pos]), None)
                if chosen is None:
                    raise WorkflowError(f"Choose someone from {group.name} for '{p['label']}'.")
                if chosen.id in seen:
                    raise WorkflowError(
                        f"{chosen.display_name} already approves step {seen[chosen.id]}; "
                        f"choose someone else for '{p['label']}' (one approval per person)."
                    )
                step.user = chosen
                seen[chosen.id] = step.sequence
                step.comment = "Chosen by the requestor."
        elif kind == RouteKind.PROJECT_LEAD:
            _check_user_step(step, req.project.project_lead if req.project else None, req, p["label"], seen)
        elif kind == RouteKind.PROGRAM_LEAD:
            _check_user_step(step, req.project.program_lead if req.project else None, req, p["label"], seen)
        else:
            _check_user_step(step, rule.user if rule else None, req, p["label"], seen)
        steps.append(step)
    return steps


def chain_preview(db: Session, req: PurchaseRequest) -> list[tuple[ApprovalStep, list[User]]]:
    """The steps the request would get if submitted now, each with the people the requestor may
    choose from (empty when there is nothing to choose). Nothing is saved."""
    req.approval_round += 1
    try:
        steps = build_chain(db, req)
    finally:
        req.approval_round -= 1
    out = []
    for s in steps:
        opts = (
            eligible_group_members(s.group, req)
            if s.kind == RouteKind.GROUP and s.group is not None and s.state == StepState.WAITING
            else []
        )
        out.append((s, sorted(opts, key=lambda u: u.display_name)))
        if s in db:
            db.expunge(s)
    return out


def _start_round(
    db: Session,
    req: PurchaseRequest,
    actor: User | None,
    reason: str,
    resume: RequestStatus | None = None,
    choices: dict[int, int] | None = None,
) -> None:
    for s in req.current_steps:
        if s.state in OPEN_STEP_STATES:
            s.state = StepState.CANCELLED
    req.approval_round += 1
    for step in build_chain(db, req, choices):
        req.steps.append(step)
    req.round_basis_total = req.approval_amount
    if resume is None:
        # Before the first approval, the amount being approved is the reference for later increases.
        req.approved_basis_total = req.round_basis_total
    req.resume_status = resume
    req.status = RequestStatus.IN_APPROVAL
    db.flush()
    audit(
        db,
        req,
        actor,
        "round_started",
        f"Approval round {req.approval_round} started: {reason}",
        steps=[f"{s.sequence}. {s.label}: {s.assignee_label} [{s.state.value}]" for s in req.current_steps],
        amount=req.approval_amount,
    )
    advance(db, req)


# --------------------------------------------------------------------------- moving through the chain


def step_recipients(req: PurchaseRequest, step: ApprovalStep) -> list[str]:
    if step.user is not None:
        return [step.user.email]
    if step.group is not None:
        return [u.email for u in eligible_group_members(step.group, req)]
    return []


_STEP_WORDS = {
    StepState.APPROVED: "done",
    StepState.SKIPPED: "skipped",
    StepState.PENDING: "WAITING NOW",
    StepState.UNASSIGNED: "waiting for an admin to pick an approver",
    StepState.WAITING: "next",
}


def _chain_text(req: PurchaseRequest) -> str:
    """One line per step, e.g. "  2. Program Lead (Morgan ProgramLead): WAITING NOW"."""
    lines = []
    for s in sorted(req.current_steps, key=lambda s: s.sequence):
        num = "Review" if s.is_review else f"{s.sequence}."
        lines.append(f"  {num} {s.label} ({s.assignee_label}): {_STEP_WORDS.get(s.state, s.state.value)}")
    return "\n".join(lines)


def notify_step(db: Session, req: PurchaseRequest, step: ApprovalStep) -> None:
    url = request_url(req)
    if step.state == StepState.PENDING:
        why = ""
        if req.resume_status is not None:
            why = (
                f"\nThis is a RE-APPROVAL: the cost rose to {money(req.approval_amount)} after the earlier approval.\n"
            )
        queue_mail(
            db,
            step_recipients(req, step),
            f"Approval needed: {_ref(req)} – {req.title}",
            f"{req.requestor.display_name} requested {req.title} ({money(req.approval_amount)}).{why}\n"
            f"You are asked to {'review' if step.is_review else 'approve'} as: {step.label}.\n\n"
            f"Review and decide: {url}\n",
        )
    elif step.state == StepState.UNASSIGNED:
        queue_mail(
            db,
            [u.email for u in admins(db)],
            f"Routing needed: {_ref(req)}",
            f"Step {step.sequence} ({step.label}) has no approver. {step.comment}\n\nAssign one: {url}\n",
        )


def _activate(db: Session, req: PurchaseRequest, step: ApprovalStep) -> None:
    # A delegation that started after the chain was built still applies.
    if step.user is not None:
        d, note = _delegated(step.user)
        if d is not step.user and d is not None and not req.is_party(d) and d.can_approve_amount(req.approval_amount):
            audit(
                db,
                req,
                None,
                "step_delegated",
                f"Step {step.sequence} ({step.label}) delegated from {step.user.display_name} to {d.display_name}",
            )
            step.user = d
            step.comment = note
    step.state = StepState.PENDING
    step.pending_since = now()
    step.last_reminded_at = None
    step.escalated_at = None
    step.reminders_sent = 0
    db.flush()
    notify_step(db, req, step)


def advance(db: Session, req: PurchaseRequest) -> None:
    """Activate the next step, or finish the round when every step is done."""
    if req.status != RequestStatus.IN_APPROVAL:
        return
    for step in sorted(req.current_steps, key=lambda s: s.sequence):
        if step.state in (StepState.APPROVED, StepState.SKIPPED):
            continue
        if step.state == StepState.WAITING:
            _activate(db, req, step)
        elif step.state == StepState.UNASSIGNED and step.pending_since is None:
            step.pending_since = now()
            notify_step(db, req, step)
        return  # stop at the first step that is not finished
    resume = req.resume_status
    req.resume_status = None
    req.approved_basis_total = req.round_basis_total  # this round's amount is now approved
    if resume is not None and resume != RequestStatus.APPROVED:
        req.status = resume
        audit(
            db,
            req,
            None,
            "reapproved",
            f"Cost increase to {money(req.approval_amount)} approved; back to {req.status_label}.",
        )
        to = [u.email for u in admins(db) if u.is_procurement_admin] + ([req.buyer.email] if req.buyer else [])
        queue_mail(
            db,
            to + party_emails(req),
            f"Cost increase approved: {_ref(req)} – {req.title}",
            f"The higher cost ({money(req.approval_amount)}) is approved.\n\n{request_url(req)}\n",
        )
        return
    req.status = RequestStatus.APPROVED
    req.approved_at = req.approved_at or now()
    audit(db, req, None, "approved", "All approvals complete; waiting for a Procurement Rep to accept it.")
    queue_mail(
        db,
        party_emails(req),
        f"Approved: {_ref(req)} – {req.title}",
        "All approvals are complete. A Procurement Rep will check it, assign the PR number and start "
        f"the purchase.\n\n{request_url(req)}\n",
    )
    queue_mail(
        db,
        procurement_emails(db),
        f"Approved, ready for Procurement: {_ref(req)} – {req.title}",
        f"{req.requestor.display_name}'s request is fully approved ({money(req.approval_amount)}).\n"
        "Next: check it is accurate, then Accept it to assign the PR number (or return it to the "
        f"requestor).\n\n{request_url(req)}\n",
    )


def submit(db: Session, req: PurchaseRequest, actor: User, choices: dict[int, int] | None = None) -> None:
    """Start approvals. `choices`: see build_chain. The PR number is assigned later, when a
    Procurement Rep accepts the approved request (HR step 6)."""
    if not req.is_party(actor) and not actor.is_admin:
        raise WorkflowError("Only the requestor (or the person who entered it for them) can submit this request.")
    if req.status not in (RequestStatus.DRAFT, RequestStatus.RETURNED):
        raise WorkflowError("This request has already been submitted.")
    problems = validate_for_submit(db, req)
    if problems:
        raise WorkflowError(" ".join(problems))
    resubmit = req.status == RequestStatus.RETURNED
    req.submitted_at = req.submitted_at or now()
    if req.cost_type == CostType.DIRECT and req.project is not None:
        # Contract details travel with the request so the buyer puts them on the PO.
        req.prime_contract = req.prime_contract or req.project.prime_contract
        req.dpas_rating = req.dpas_rating or req.project.dpas_rating
        req.flowdown_clauses = req.flowdown_clauses or req.project.flowdown_clauses
    audit(
        db,
        req,
        actor,
        "resubmitted" if resubmit else "submitted",
        f"{'Resubmitted' if resubmit else 'Submitted'} {_ref(req)} for {money(req.total)}",
    )
    _start_round(db, req, actor, "resubmitted after changes" if resubmit else "submitted", choices=choices)
    if get_app_settings(db).notify_on_submit and req.status == RequestStatus.IN_APPROVAL:
        verb = "Resubmitted" if resubmit else "Submitted"
        queue_mail(
            db,
            party_emails(req),
            f"{verb}: {_ref(req)} – {req.title}",
            f"{verb} for approval: {req.title} ({money(req.approval_amount)}).\n\n"
            f"Approval steps:\n{_chain_text(req)}\n\n"
            f"You'll get an email as each step is decided. Track it here: {request_url(req)}\n",
        )


def can_decide(req: PurchaseRequest, step: ApprovalStep, user: User) -> tuple[bool, str]:
    if req.status != RequestStatus.IN_APPROVAL or step.round != req.approval_round:
        return False, "This request is not waiting on approvals."
    if step.state != StepState.PENDING:
        return False, "This step is not the current step."
    if req.is_party(user):
        return False, "You cannot approve your own request (or one you entered for someone else)."
    if not user.is_active:
        return False, "Your account is inactive."
    if step.rerouted_by_id == user.id:
        return False, "You re-routed this step, so a different person must decide it."
    for other in req.current_steps:
        if other.id != step.id and other.decided_by_id == user.id and other.state == StepState.APPROVED:
            return False, f"You already approved step {other.sequence}; a different person must decide this one."
    if not user.can_approve_amount(req.approval_amount):
        return False, f"{money(req.approval_amount)} is over your approval limit ({money(user.approval_limit)})."
    if step.user_id is not None:
        if step.user_id != user.id:
            return False, f"This step is assigned to {step.assignee_label}."
    elif step.group is not None:
        if user not in step.group.members:
            return False, f"Only members of {step.group.name} can decide this step."
    else:
        return False, "This step has no approver yet."
    return True, ""


def decide(db: Session, req: PurchaseRequest, step: ApprovalStep, user: User, decision: str, comment: str) -> None:
    ok, why = can_decide(req, step, user)
    if not ok:
        raise WorkflowError(why)
    if decision not in ("approve", "reject", "return"):
        raise WorkflowError("Unknown decision.")
    comment = comment.strip()
    if decision in ("reject", "return") and not comment:
        raise WorkflowError("Add a comment explaining why, so the requestor knows what to fix.")
    step.decided_by_id = user.id
    step.decided_at = now()
    step.comment = comment
    if decision == "approve":
        step.state = StepState.APPROVED
        audit(db, req, user, "step_approved", f"Step {step.sequence} ({step.label}) approved", comment=comment)
        db.flush()
        advance(db, req)
        if req.status == RequestStatus.IN_APPROVAL and get_app_settings(db).notify_on_step:
            # The final approval sends its own "Approved" email instead.
            done = "review completed" if step.is_review else "approved"
            queue_mail(
                db,
                party_emails(req),
                f"Step {done}: {_ref(req)} – {req.title}",
                f"{user.display_name} ({step.label}) {done} your request."
                f"{(' Comment: ' + comment) if comment else ''}\n\n"
                f"Approval steps:\n{_chain_text(req)}\n\n{request_url(req)}\n",
            )
        return
    for other in req.current_steps:
        if other.id != step.id and other.state in OPEN_STEP_STATES:
            other.state = StepState.CANCELLED
    step.state = StepState.REJECTED if decision == "reject" else StepState.RETURNED
    if req.resume_status is not None:
        # A cost increase after approval was not approved. The original approval still stands;
        # Procurement must bring the cost back within tolerance (ordering/closing is blocked until then).
        back = req.resume_status
        req.resume_status = None
        req.status = back
        audit(
            db,
            req,
            user,
            "overrun_not_approved",
            f"Cost increase to {money(req.approval_amount)} not approved by {step.label}",
            comment=comment,
        )
        to = [u.email for u in admins(db) if u.is_procurement_admin] + ([req.buyer.email] if req.buyer else [])
        queue_mail(
            db,
            to + party_emails(req),
            f"Cost increase NOT approved: {_ref(req)}",
            f"{user.display_name} ({step.label}) did not approve the higher cost.\nComment: {comment}\n\n"
            "Procurement: reduce the amount with the vendor, cancel or return items, then update the "
            f"request. It can't be ordered or closed until the cost is back within tolerance.\n\n{request_url(req)}\n",
        )
        return
    if decision == "reject":
        req.status = RequestStatus.REJECTED
        verb = "rejected"
    else:
        req.status = RequestStatus.RETURNED
        verb = "returned for changes"
    audit(db, req, user, f"step_{decision}", f"Step {step.sequence} ({step.label}) {verb}", comment=comment)
    queue_mail(
        db,
        party_emails(req),
        f"{_ref(req)} {verb}: {req.title}",
        f"{user.display_name} ({step.label}) {verb} your request.\n\nComment: {comment}\n\n{request_url(req)}\n",
    )


# --------------------------------------------------------------------------- cost increases


def tolerance_limit(db: Session, req: PurchaseRequest) -> Decimal | None:
    """Above this amount, approvals must run (again). While a round is running it is measured
    against what that round is approving; otherwise against what was last approved."""
    basis = req.round_basis_total if req.status == RequestStatus.IN_APPROVAL else req.approved_basis_total
    if basis is None:
        return None
    pct = get_app_settings(db).overrun_tolerance_pct
    return (basis * (1 + pct / 100)).quantize(Decimal("0.01"))


def exceeds_tolerance(db: Session, req: PurchaseRequest) -> bool:
    limit = tolerance_limit(db, req)
    return limit is not None and req.approval_amount > limit


def check_overrun(db: Session, req: PurchaseRequest, actor: User | None, what: str) -> bool:
    """Start re-approval if the amount is now more than the tolerance above what was approved.
    Returns True if a new round started."""
    if not exceeds_tolerance(db, req):
        return False
    pct = get_app_settings(db).overrun_tolerance_pct
    basis = (req.round_basis_total if req.status == RequestStatus.IN_APPROVAL else req.approved_basis_total) or Decimal(
        "0"
    )
    reason = f"{what}: {money(req.approval_amount)} is more than {qty(pct)}% over the approved {money(basis)}"
    if req.status == RequestStatus.IN_APPROVAL:
        _start_round(db, req, actor, reason, resume=req.resume_status)
        return True
    if req.status in (RequestStatus.APPROVED, RequestStatus.ORDERED, RequestStatus.RECEIVED):
        _start_round(db, req, actor, reason, resume=req.status)
        return True
    return False


def after_admin_edit(db: Session, req: PurchaseRequest, admin: User, old_amount: Decimal) -> None:
    check_overrun(db, req, admin, f"edited by admin (was {money(old_amount)})")


# --------------------------------------------------------------------------- admin re-routing


def require_admin(user: User, req: PurchaseRequest | None = None) -> None:
    if not user.is_admin:
        raise WorkflowError("Only Procurement or Finance admins can do this.")
    if req is not None and req.is_party(user):
        raise WorkflowError("This is your own request, so another admin must do this (separation of duties).")


def _require_open_step(req: PurchaseRequest, step: ApprovalStep) -> None:
    if req.status != RequestStatus.IN_APPROVAL or step.round != req.approval_round:
        raise WorkflowError("Only steps in the current approval round can be changed.")
    if step.state not in OPEN_STEP_STATES:
        raise WorkflowError("This step is already decided; restart approvals to change it.")


def _check_assignee(
    db: Session, req: PurchaseRequest, admin: User, user: User | None, group: ApprovalGroup | None
) -> None:
    if (user is None) == (group is None):
        raise WorkflowError("Choose either one person or one group.")
    if user is not None:
        if req.is_party(user):
            raise WorkflowError("The requestor cannot approve their own request.")
        if user.id == admin.id:
            raise WorkflowError("You can't route a step to yourself; choose someone else (separation of duties).")
        if not user.can_approve_amount(req.approval_amount):
            raise WorkflowError(f"{money(req.approval_amount)} is over {user.display_name}'s approval limit.")
    if group is not None and not eligible_group_members(group, req):
        raise WorkflowError(f"{group.name} has no members who could approve this (not the requestor, within limit).")


def reassign_step(
    db: Session,
    req: PurchaseRequest,
    step: ApprovalStep,
    admin: User,
    user: User | None,
    group: ApprovalGroup | None,
    reason: str,
) -> None:
    require_admin(admin, req)
    _require_open_step(req, step)
    _check_assignee(db, req, admin, user, group)
    before = step.assignee_label
    step.user, step.group = user, group
    step.kind = RouteKind.USER if user else RouteKind.GROUP
    step.rerouted_by_id = admin.id
    was_pending = step.state == StepState.PENDING
    if step.state == StepState.UNASSIGNED:
        step.state = StepState.WAITING
        step.pending_since = None
    db.flush()
    audit(
        db,
        req,
        admin,
        "step_reassigned",
        f"Step {step.sequence} ({step.label}) reassigned from {before} to {step.assignee_label}",
        reason=reason,
    )
    if was_pending:
        step.pending_since = now()
        step.last_reminded_at = step.escalated_at = None
        step.reminders_sent = 0
        notify_step(db, req, step)
    else:
        advance(db, req)


def skip_step(db: Session, req: PurchaseRequest, step: ApprovalStep, admin: User, reason: str) -> None:
    require_admin(admin, req)
    _require_open_step(req, step)
    if not reason.strip():
        raise WorkflowError("A reason is required to skip an approval step.")
    step.state = StepState.SKIPPED
    step.decided_by_id = admin.id
    step.decided_at = now()
    step.comment = f"Skipped by admin: {reason.strip()}"
    audit(db, req, admin, "step_skipped", f"Step {step.sequence} ({step.label}) skipped", reason=reason)
    db.flush()
    advance(db, req)


def add_step(
    db: Session,
    req: PurchaseRequest,
    admin: User,
    label: str,
    user: User | None,
    group: ApprovalGroup | None,
    reason: str,
) -> None:
    require_admin(admin, req)
    if req.status != RequestStatus.IN_APPROVAL:
        raise WorkflowError("Steps can only be added while the request is in approval.")
    if len(req.approver_steps) >= MAX_APPROVERS:
        raise WorkflowError(f"This request already has {MAX_APPROVERS} approval steps (the limit).")
    _check_assignee(db, req, admin, user, group)
    seq = max((s.sequence for s in req.current_steps), default=0) + 1
    step = ApprovalStep(
        round=req.approval_round,
        sequence=seq,
        label=label.strip() or "Additional approver",
        kind=RouteKind.USER if user else RouteKind.GROUP,
        user=user,
        group=group,
        state=StepState.WAITING,
        rerouted_by_id=admin.id,
    )
    req.steps.append(step)
    db.flush()
    audit(db, req, admin, "step_added", f"Step {seq} ({step.label}) added: {step.assignee_label}", reason=reason)
    advance(db, req)


def remove_step(db: Session, req: PurchaseRequest, step: ApprovalStep, admin: User, reason: str) -> None:
    require_admin(admin, req)
    _require_open_step(req, step)
    if not reason.strip():
        raise WorkflowError("A reason is required to remove an approval step.")
    label, assignee, seq = step.label, step.assignee_label, step.sequence
    req.steps.remove(step)
    db.flush()
    if seq > 0:  # close the gap so approver sequences stay 1..n (reviews are 0)
        for s in sorted(req.current_steps, key=lambda s: s.sequence):
            if s.sequence > seq:
                s.sequence -= 1
                db.flush()
    audit(db, req, admin, "step_removed", f"Step {seq} ({label}, {assignee}) removed", reason=reason)
    advance(db, req)


def restart_approvals(db: Session, req: PurchaseRequest, admin: User, reason: str) -> None:
    require_admin(admin, req)
    if req.status not in (RequestStatus.IN_APPROVAL, RequestStatus.APPROVED):
        raise WorkflowError("Approvals can only be restarted while in approval or approved (not yet ordered).")
    if not reason.strip():
        raise WorkflowError("A reason is required to restart approvals.")
    _start_round(db, req, admin, f"restarted by admin: {reason.strip()}", resume=req.resume_status)


# --------------------------------------------------------------------------- reminders


def business_days_between(start: datetime, end: datetime) -> int:
    """Weekdays after start's date up to and including end's date (holidays not excluded)."""
    d, end_date, n = local_date(start), local_date(end), 0
    while d < end_date:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


def send_reminders(db: Session, at: datetime | None = None) -> tuple[int, int]:
    """Remind approvers after `reminder_after_days`, then every `reminder_repeat_days`, up to
    `reminder_max` reminders per step (0 = no limit); tell admins once after `escalate_after_days`.
    A setting of 0 days turns that email off. Returns (reminders, escalations). Caller commits."""
    at = at or now()
    s = get_app_settings(db)
    reminders = escalations = 0
    q = (
        select(ApprovalStep)
        .join(PurchaseRequest)
        .where(
            PurchaseRequest.status == RequestStatus.IN_APPROVAL,
            ApprovalStep.round == PurchaseRequest.approval_round,
            ApprovalStep.state.in_([StepState.PENDING, StepState.UNASSIGNED]),
            ApprovalStep.pending_since.is_not(None),
        )
    )
    for step in db.scalars(q).all():
        req = step.request
        since = step.pending_since
        if since.tzinfo is None:  # SQLite returns naive datetimes; they are UTC
            since = since.replace(tzinfo=UTC)
        waited = business_days_between(since, at)
        last = (
            step.last_reminded_at.replace(tzinfo=UTC)
            if step.last_reminded_at and step.last_reminded_at.tzinfo is None
            else step.last_reminded_at
        )
        due = s.reminder_after_days > 0 and waited >= s.reminder_after_days
        repeat_ok = last is None or business_days_between(last, at) >= max(1, s.reminder_repeat_days)
        under_cap = s.reminder_max <= 0 or step.reminders_sent < s.reminder_max
        if due and repeat_ok and under_cap:
            to = step_recipients(req, step) if step.state == StepState.PENDING else [u.email for u in admins(db)]
            n = step.reminders_sent + 1
            of = f" of {s.reminder_max}" if s.reminder_max > 0 else ""
            queue_mail(
                db,
                to,
                f"Reminder: {_ref(req)} waiting {waited} business days – {req.title}",
                f"Reminder {n}{of}: {req.requestor.display_name}'s request {req.title} "
                f"({money(req.approval_amount)}) is waiting on {step.label} ({step.assignee_label}) "
                f"since {since:%Y-%m-%d} UTC.\n\nReview and decide: {request_url(req)}\n\n"
                "Out of office? Set a delegate under Out of office so requests go to them.\n",
            )
            step.last_reminded_at = at
            step.reminders_sent += 1
            reminders += 1
        if s.escalate_after_days > 0 and waited >= s.escalate_after_days and step.escalated_at is None:
            queue_mail(
                db,
                [u.email for u in admins(db)],
                f"Escalation: {_ref(req)} stuck at {step.label}",
                f"Step {step.sequence} ({step.label}, {step.assignee_label}) has waited {waited} business "
                f"days. Consider reassigning it.\n\n{request_url(req)}\n",
            )
            step.escalated_at = at
            audit(
                db,
                req,
                None,
                "escalated",
                f"Step {step.sequence} ({step.label}) escalated after {waited} business days",
            )
            escalations += 1
    return reminders, escalations


# --------------------------------------------------------------------------- delegation


def set_delegation(db: Session, user: User, delegate: User | None, until: date | None, actor: User) -> int:
    """Set or clear out-of-office delegation. Moves the user's open steps to the delegate.
    Returns how many steps moved. Caller commits."""
    from app.authority import check_delegation

    if actor.id != user.id:
        require_admin(actor)
    check_delegation(db, actor, user, delegate)
    if delegate is None:
        user.delegate, user.delegate_until = None, None
        audit(db, None, actor, "delegation_cleared", f"{user.display_name} is no longer delegating approvals")
        return 0
    if delegate.id == user.id or not delegate.is_active:
        raise WorkflowError("Choose an active person other than yourself.")
    if until is None or until < today():
        raise WorkflowError("Choose the last day you are out (today or later).")
    if delegate.active_delegate(today()) is not None:
        raise WorkflowError(f"{delegate.display_name} is also delegating right now; choose someone else.")
    user.delegate, user.delegate_until = delegate, until
    audit(
        db,
        None,
        actor,
        "delegation_set",
        f"{user.display_name} delegates approvals to {delegate.display_name} until {until}",
    )
    moved = 0
    q = (
        select(ApprovalStep)
        .join(PurchaseRequest)
        .where(
            PurchaseRequest.status == RequestStatus.IN_APPROVAL,
            ApprovalStep.round == PurchaseRequest.approval_round,
            ApprovalStep.user_id == user.id,
            ApprovalStep.state.in_([StepState.WAITING, StepState.PENDING]),
        )
    )
    for step in db.scalars(q).all():
        req = step.request
        if req.is_party(delegate) or not delegate.can_approve_amount(req.approval_amount):
            continue  # stays with the user; admins can reassign it
        step.user = delegate
        step.comment = f"Delegated by {user.display_name} (out of office until {until})."
        audit(
            db,
            req,
            actor,
            "step_delegated",
            f"Step {step.sequence} ({step.label}) delegated to {delegate.display_name}",
        )
        if step.state == StepState.PENDING:
            step.pending_since = now()
            notify_step(db, req, step)
        moved += 1
    return moved


# --------------------------------------------------------------------------- status changes


ADMIN_STATUS_MOVES: dict[RequestStatus, set[RequestStatus]] = {
    RequestStatus.APPROVED: {RequestStatus.ORDERED, RequestStatus.CANCELLED},
    # Received happens when the requestor confirms receipt of every line (app/purchasing/fulfilment.py).
    RequestStatus.ORDERED: {RequestStatus.CANCELLED},
    RequestStatus.RECEIVED: {RequestStatus.CLOSED},
    RequestStatus.CLOSED: {RequestStatus.RECEIVED},
    RequestStatus.IN_APPROVAL: {RequestStatus.CANCELLED},
    RequestStatus.RETURNED: {RequestStatus.CANCELLED},
    RequestStatus.DRAFT: {RequestStatus.CANCELLED},
    RequestStatus.REJECTED: set(),
    RequestStatus.CANCELLED: set(),
}


def _check_order_gate(db: Session, req: PurchaseRequest, admin: User, reason: str, override: bool) -> None:
    """Every order check must pass; SAM.gov results may be overridden with a reason (pilot), which is audited."""
    from app import purchasing

    hard, sam = purchasing.order_blockers(db, req)
    if hard:
        raise WorkflowError("Before ordering: " + " ".join(hard + sam))
    if sam and not (override and reason.strip()):
        raise WorkflowError(
            "SAM.gov: "
            + " ".join(sam)
            + " To order anyway, tick 'order despite the SAM.gov results' and give a reason."
        )
    if sam:
        audit(db, req, admin, "ordered_despite_sam", "Ordered despite SAM.gov results", items=sam, reason=reason)


def set_status(
    db: Session, req: PurchaseRequest, admin: User, new: RequestStatus, reason: str, *, override: bool = False
) -> None:
    from app import purchasing

    require_admin(admin, req)
    if new not in ADMIN_STATUS_MOVES[req.status]:
        raise WorkflowError(f"Cannot move a request from '{req.status_label}' to '{new.value}'.")
    if new == RequestStatus.ORDERED:
        _check_order_gate(db, req, admin, reason, override)
    if new == RequestStatus.CLOSED:
        problems = purchasing.closeout_problems(db, req)
        if problems and not (override and reason.strip()):
            raise WorkflowError(
                "Closeout checklist not complete: "
                + " ".join(problems)
                + " To close anyway, tick 'close with exceptions' and give a reason."
            )
        if problems:
            audit(
                db,
                req,
                admin,
                "closed_with_exceptions",
                "Closed with open checklist items",
                items=problems,
                reason=reason,
            )
    if new == RequestStatus.CANCELLED and not reason.strip():
        raise WorkflowError("A reason is required to cancel a request.")
    old = req.status
    if new == RequestStatus.CANCELLED:
        for s in req.current_steps:
            if s.state in OPEN_STEP_STATES:
                s.state = StepState.CANCELLED
    if new == RequestStatus.ORDERED:
        purchasing.on_ordered(db, req, admin)
    if new == RequestStatus.CLOSED:
        req.closed_at = now()
    req.status = new
    audit(db, req, admin, "status_changed", f"Status {old.value} → {new.value}", reason=reason)
    queue_mail(
        db,
        party_emails(req),
        f"{_ref(req)} is now {req.status_label}: {req.title}",
        f"Status changed to {req.status_label}.{(' Note: ' + reason) if reason else ''}\n\n{request_url(req)}\n",
    )


def cancel_by_requestor(db: Session, req: PurchaseRequest, user: User, reason: str) -> None:
    if not req.is_party(user):
        raise WorkflowError("Only the requestor can withdraw this request.")
    if req.status not in (RequestStatus.DRAFT, RequestStatus.RETURNED) and not (
        req.status == RequestStatus.IN_APPROVAL and req.resume_status is None
    ):
        raise WorkflowError("Approved requests can only be cancelled by Procurement.")
    for s in req.current_steps:
        if s.state in OPEN_STEP_STATES:
            s.state = StepState.CANCELLED
    req.status = RequestStatus.CANCELLED
    audit(db, req, user, "withdrawn", "Withdrawn by requestor", reason=reason)


# --------------------------------------------------------------------------- visibility


def can_view(req: PurchaseRequest, user: User) -> bool:
    if user.is_admin or req.is_party(user) or req.buyer_id == user.id:
        return True
    for s in req.steps:
        if s.user_id == user.id or s.decided_by_id == user.id:
            return True
        if s.group is not None and user in s.group.members:
            return True
    return False


def can_requestor_edit(req: PurchaseRequest, user: User) -> bool:
    return req.is_party(user) and req.status in (RequestStatus.DRAFT, RequestStatus.RETURNED)


def pending_for(db: Session, user: User) -> list[tuple[PurchaseRequest, ApprovalStep]]:
    group_ids = [g.id for g in user.groups]
    q = (
        select(ApprovalStep)
        .join(PurchaseRequest)
        .where(PurchaseRequest.status == RequestStatus.IN_APPROVAL)
        .where(ApprovalStep.state == StepState.PENDING)
        .where(ApprovalStep.round == PurchaseRequest.approval_round)
    )
    out = []
    for step in db.scalars(q).all():
        assigned = step.user_id == user.id or (step.user_id is None and step.group_id in group_ids)
        if assigned and can_decide(step.request, step, user)[0]:
            out.append((step.request, step))
    return out
