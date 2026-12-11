"""Approval workflow rules. Each test names the rule it proves."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app import workflow as wf
from app.config import get_settings
from app.models import (
    Account,
    ApprovalGroup,
    CompetitionType,
    CostType,
    LineItem,
    Location,
    OutboxMessage,
    Project,
    PurchaseCategory,
    PurchaseRequest,
    RequestStatus,
    StepState,
)


def make_request(db, requestor, cost_type=CostType.DIRECT, amount="100.00", project=None, category="Office supplies"):
    acct = db.scalar(select(Account).where(Account.cost_type == cost_type, Account.number != "OTHER"))
    req = PurchaseRequest(
        title="Test purchase",
        requestor=requestor,
        cost_type=cost_type,
        account=acct,
        project=(project or db.scalar(select(Project))) if cost_type == CostType.DIRECT else None,
        location=db.scalar(select(Location).where(Location.is_remote.is_(False))),
        need_by_date=wf.today() + timedelta(days=30),
        category=db.scalar(select(PurchaseCategory).where(PurchaseCategory.name == category)),
        competition_type=CompetitionType.COMPETED,
        quotes_received=2,
    )
    req.lines.append(LineItem(position=1, description="Widget", quantity=Decimal("1"), unit_price=Decimal(amount)))
    db.add(req)
    db.flush()
    return req


def states(req):
    return [(s.label, s.state) for s in req.current_steps]


def test_direct_routes_project_lead_program_lead_finance(db, users):
    req = make_request(db, users["requestor"])
    wf.submit(db, req, users["requestor"])
    assert [s.label for s in req.current_steps] == ["Project Lead", "Program Lead", "Finance"]
    assert req.current_steps[0].user == users["projlead"]
    assert req.current_steps[0].state == StepState.PENDING
    assert req.current_steps[1].state == StepState.WAITING
    # The PR number comes later, when a Procurement Rep accepts the approved request.
    assert req.pr_number is None and req.status == RequestStatus.IN_APPROVAL


def test_full_direct_approval_reaches_approved_and_emails(db, users):
    req = make_request(db, users["requestor"])
    wf.submit(db, req, users["requestor"])
    for who in ("projlead", "proglead", "finance"):
        step = next(s for s in req.current_steps if s.state == StepState.PENDING)
        wf.decide(db, req, step, users[who], "approve", "")
    assert req.status == RequestStatus.APPROVED
    subjects = [m.subject for m in db.scalars(select(OutboxMessage)).all()]
    assert any(s.startswith("Approved:") for s in subjects)


def test_indirect_routes_hr_exec_then_finance_in_sequence(db, users):
    req = make_request(db, users["requestor"], CostType.INDIRECT)
    wf.submit(db, req, users["requestor"])
    assert [s.label for s in req.current_steps] == ["HR / Executive", "Finance"]
    first, second = req.current_steps
    ok, _ = wf.can_decide(req, second, users["finance"])
    assert not ok, "Finance must wait for HR/Exec"
    wf.decide(db, req, first, users["hr"], "approve", "")
    wf.decide(db, req, second, users["finance"], "approve", "")
    assert req.status == RequestStatus.APPROVED


def test_threshold_adds_fourth_approver(db, users):
    s = wf.get_app_settings(db)
    s.threshold_amount = Decimal("5000")
    req = make_request(db, users["requestor"], amount="5000.01")
    wf.submit(db, req, users["requestor"])
    assert len(req.current_steps) == 4
    assert req.current_steps[-1].group.name == "Executive"
    small = make_request(db, users["requestor"], amount="5000.00")
    wf.submit(db, small, users["requestor"])
    assert len(small.current_steps) == 3, "exactly at the threshold does not add a step"


def test_no_self_approval_requestor_is_project_lead(db, users):
    req = make_request(db, users["projlead"])
    wf.submit(db, req, users["projlead"])
    assert req.current_steps[0].state == StepState.UNASSIGNED
    assert req.current_steps[1].state == StepState.WAITING
    assert req.status == RequestStatus.IN_APPROVAL


def test_requestor_in_group_cannot_approve_group_step(db, users):
    req = make_request(db, users["exec"], CostType.INDIRECT)
    wf.submit(db, req, users["exec"])
    ok, why = wf.can_decide(req, req.current_steps[0], users["exec"])
    assert not ok and "own request" in why
    assert wf.can_decide(req, req.current_steps[0], users["hr"])[0]


def test_one_person_one_step_per_round(db, users):
    # exec is in both HR/Executive and Executive (threshold) groups.
    s = wf.get_app_settings(db)
    s.threshold_amount = Decimal("10")
    req = make_request(db, users["requestor"], CostType.INDIRECT, amount="50")
    wf.submit(db, req, users["requestor"])
    hr_step, fin_step, exec_step = req.current_steps
    wf.decide(db, req, hr_step, users["exec"], "approve", "")
    wf.decide(db, req, fin_step, users["finance"], "approve", "")
    ok, why = wf.can_decide(req, exec_step, users["exec"])
    assert not ok and "already approved" in why


def test_duplicate_person_in_chain_is_skipped(db, users):
    p = db.scalar(select(Project))
    p.program_lead = users["projlead"]
    req = make_request(db, users["requestor"], project=p)
    wf.submit(db, req, users["requestor"])
    assert req.current_steps[1].state == StepState.SKIPPED
    assert "same person" in req.current_steps[1].comment


def test_missing_project_lead_makes_unassigned_step_and_alerts_admins(db, users):
    p = db.scalar(select(Project))
    p.project_lead = None
    req = make_request(db, users["requestor"], project=p)
    wf.submit(db, req, users["requestor"])
    assert req.current_steps[0].state == StepState.UNASSIGNED
    assert any(m.subject.startswith("Routing needed") for m in db.scalars(select(OutboxMessage)))
    wf.reassign_step(db, req, req.current_steps[0], users["buyer"], users["exec"], None, "lead on leave")
    assert req.current_steps[0].state == StepState.PENDING


def test_reject_ends_request_and_requires_comment(db, users):
    req = make_request(db, users["requestor"])
    wf.submit(db, req, users["requestor"])
    with pytest.raises(wf.WorkflowError):
        wf.decide(db, req, req.current_steps[0], users["projlead"], "reject", "")
    wf.decide(db, req, req.current_steps[0], users["projlead"], "reject", "Not in budget")
    assert req.status == RequestStatus.REJECTED
    assert all(s.state != StepState.WAITING for s in req.current_steps)


def test_return_then_resubmit_starts_new_round(db, users):
    req = make_request(db, users["requestor"])
    wf.submit(db, req, users["requestor"])
    number = req.pr_number
    wf.decide(db, req, req.current_steps[0], users["projlead"], "return", "Add a quote")
    assert req.status == RequestStatus.RETURNED and wf.can_requestor_edit(req, users["requestor"])
    wf.submit(db, req, users["requestor"])
    assert req.approval_round == 2 and req.pr_number == number
    assert req.current_steps[0].state == StepState.PENDING


def test_admin_add_step_respects_max_four(db, users):
    req = make_request(db, users["requestor"])
    wf.submit(db, req, users["requestor"])
    fin = db.scalar(select(ApprovalGroup).where(ApprovalGroup.name == "Executive"))
    wf.add_step(db, req, users["buyer"], "Contracts", None, fin, "large buy")
    assert len(req.current_steps) == 4
    with pytest.raises(wf.WorkflowError, match="limit"):
        wf.add_step(db, req, users["buyer"], "Fifth", users["hr"], None, "too many")


def test_admin_skip_and_remove_need_reason(db, users):
    req = make_request(db, users["requestor"])
    wf.submit(db, req, users["requestor"])
    with pytest.raises(wf.WorkflowError):
        wf.skip_step(db, req, req.current_steps[0], users["buyer"], "")
    wf.skip_step(db, req, req.current_steps[0], users["buyer"], "Lead approved by email, attached")
    assert req.current_steps[1].state == StepState.PENDING
    wf.remove_step(db, req, req.current_steps[1], users["buyer"], "No program lead for this project")
    assert [s.sequence for s in req.current_steps] == [1, 2]
    assert req.current_steps[1].state == StepState.PENDING


def test_non_admin_cannot_reroute(db, users):
    req = make_request(db, users["requestor"])
    wf.submit(db, req, users["requestor"])
    with pytest.raises(wf.WorkflowError, match="admins"):
        wf.skip_step(db, req, req.current_steps[0], users["projlead"], "because")


def test_total_increase_after_approval_restarts_round(db, users):
    req = make_request(db, users["requestor"])
    wf.submit(db, req, users["requestor"])
    wf.decide(db, req, req.current_steps[0], users["projlead"], "approve", "")
    old = req.total
    req.lines[0].unit_price = Decimal("150.00")
    wf.after_admin_edit(db, req, users["buyer"], old)
    assert req.approval_round == 2
    assert req.current_steps[0].state == StepState.PENDING


def test_validation_blocks_incomplete_submit(db, users):
    req = PurchaseRequest(title="x", requestor=users["requestor"], cost_type=CostType.DIRECT)
    db.add(req)
    db.flush()
    with pytest.raises(wf.WorkflowError) as e:
        wf.submit(db, req, users["requestor"])
    msg = str(e.value)
    assert "line item" in msg and "Project" in msg and "Direct account" in msg
    assert "need this by" in msg and "category" in msg and "vendor was chosen" in msg


@pytest.mark.parametrize(
    ("when", "start", "fy"),
    [((2026, 7, 2), 7, 2027), ((2026, 6, 30), 7, 2026), ((2026, 10, 1), 10, 2027), ((2026, 3, 1), 1, 2026)],
)
def test_fiscal_year(when, start, fy):
    assert wf.fiscal_year(date(*when), start) == fy  # business dates; the evening boundary is REQ-015


def test_pr_numbers_are_sequential_per_fiscal_year(db):
    a = wf.next_pr_number(db, datetime(2026, 7, 2, tzinfo=UTC))
    b = wf.next_pr_number(db, datetime(2026, 8, 1, tzinfo=UTC))
    assert (a, b) == ("001-27", "002-27")


def test_routing_config_rejects_more_than_four(db, users):
    from app.models import RouteKind, RouteRule

    s = wf.get_app_settings(db)
    s.threshold_amount = Decimal("1")
    g = db.scalar(select(ApprovalGroup))
    db.add(RouteRule(cost_type=CostType.DIRECT, sequence=4, kind=RouteKind.GROUP, label="Extra", group=g))
    db.flush()
    assert any("limit" in p for p in wf.validate_rules(db))


def test_REQ_001_single_person_routing_cannot_auto_approve(db, users):
    """Requirement REQ-001: a request is never approved without an independent approver.

    Every routing rule names the requestor, so every step used to be skipped and the request
    approved itself. Each step must now wait for an admin to assign someone else."""
    from app.models import RouteKind, RouteRule

    lead = users["projlead"]
    for rule in db.scalars(select(RouteRule).where(RouteRule.cost_type == CostType.DIRECT)).all():
        rule.kind, rule.user, rule.group = RouteKind.USER, lead, None
    req = make_request(db, lead)
    wf.submit(db, req, lead)
    assert req.status == RequestStatus.IN_APPROVAL
    assert req.approved_at is None
    assert all(s.state in (StepState.UNASSIGNED, StepState.WAITING) for s in req.current_steps)
    assert req.current_steps[0].state == StepState.UNASSIGNED


def test_REQ_001_unassigned_self_step_can_be_reassigned_to_another_approver(db, users):
    """Requirement REQ-001: an admin resolves the self-approval step by picking another approver."""
    req = make_request(db, users["projlead"])
    wf.submit(db, req, users["projlead"])
    step = req.current_steps[0]
    wf.reassign_step(db, req, step, users["buyer"], users["proglead"], None, "requestor is the lead")
    assert step.state == StepState.PENDING and step.user == users["proglead"]


def test_REQ_001_duplicate_skip_is_backed_by_a_real_approval(db, users):
    """Requirement REQ-001: a duplicate person is skipped only because their other step stands, and
    that earlier step is never the requestor's."""
    p = db.scalar(select(Project))
    p.program_lead = users["projlead"]
    req = make_request(db, users["requestor"], project=p)
    wf.submit(db, req, users["requestor"])
    first, second = req.current_steps[0], req.current_steps[1]
    assert second.state == StepState.SKIPPED
    assert first.user == users["projlead"] and not req.is_party(first.user)


def test_REQ_015_business_dates_are_dates_in_the_business_timezone(monkeypatch):
    """Requirement REQ-015: a business date is the date in PT_TIMEZONE, not the UTC date, so work recorded in
    the evening is dated that day and falls in the right fiscal year. Stored timestamps stay UTC; SQLite returns
    them without a zone, which still means UTC."""
    monkeypatch.setenv("PT_TIMEZONE", "America/Chicago")
    get_settings.cache_clear()
    evening = datetime(2026, 12, 11, 3, 30, tzinfo=UTC)  # 9:30 pm on Thursday 10 December in Chicago
    monkeypatch.setattr(wf, "now", lambda: evening)
    assert wf.today() == date(2026, 12, 10)
    assert wf.local_date(datetime(2026, 12, 11, 3, 30)) == date(2026, 12, 10)  # as SQLite returns it
    june_30_evening = datetime(2026, 7, 1, 2, 0, tzinfo=UTC)  # 9 pm on 30 June in Chicago
    assert wf.fiscal_year(june_30_evening, 7) == 2026
    friday_evening = datetime(2026, 12, 12, 3, 0, tzinfo=UTC)  # 9 pm on Friday 11 December in Chicago
    assert wf.business_days_between(evening, friday_evening) == 1
