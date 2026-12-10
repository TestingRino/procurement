"""Separation of duties for approval authority: an admin cannot grant themselves authority."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app import workflow as wf
from app.models import AuditEvent, CostType, RouteKind, RouteRule
from tests.conftest import login
from tests.test_workflow import make_request

TOMORROW = date.today() + timedelta(days=1)


def test_REQ_003_admin_cannot_delegate_another_approvers_steps_to_themselves(db, users):
    """Requirement REQ-003: set_delegation refuses an admin delegating someone else's steps to the admin."""
    req = make_request(db, users["requestor"])
    wf.submit(db, req, users["requestor"])
    with pytest.raises(wf.WorkflowError, match="another admin"):
        wf.set_delegation(db, users["projlead"], users["buyer"], TOMORROW, users["buyer"])
    assert users["projlead"].delegate is None
    assert req.current_steps[0].user == users["projlead"]


def test_REQ_003_admin_may_delegate_to_someone_else_and_users_may_delegate_to_anyone(db, users):
    """Requirement REQ-003: the rule is only about the admin favouring themselves."""
    wf.set_delegation(db, users["projlead"], users["exec"], TOMORROW, users["buyer"])
    assert users["projlead"].delegate == users["exec"]
    wf.set_delegation(db, users["buyer2"], users["buyer"], TOMORROW, users["buyer2"])
    assert users["buyer2"].delegate == users["buyer"]


def test_REQ_003_delegation_route_refuses_self_delegation(client, db, users):
    """Requirement REQ-003: the admin delegation route shows the refusal and changes nothing."""
    csrf = login(client, users["buyer"])
    r = client.post(
        f"/admin/users/{users['projlead'].id}/delegation",
        data={"csrf_token": csrf, "delegate_id": str(users["buyer"].id), "until": TOMORROW.isoformat()},
        follow_redirects=True,
    )
    assert "another admin must make this change" in r.text
    db.expire_all()
    assert users["projlead"].delegate is None


def _save_user(client, csrf, u, limit):
    return client.post(
        "/admin/users",
        data={
            "csrf_token": csrf,
            "id": str(u.id),
            "approval_limit": limit,
            "is_active": "on",
            "display_name": u.display_name,
        },
        follow_redirects=True,
    )


def test_REQ_003_admin_cannot_raise_own_approval_limit(client, db, users):
    """Requirement REQ-003: raising (or removing) one's own limit is refused; lowering and others' are allowed."""
    users["buyer"].approval_limit = Decimal("1000")
    db.commit()
    csrf = login(client, users["buyer"])
    assert "another admin must make this change" in _save_user(client, csrf, users["buyer"], "5000").text
    assert "another admin must make this change" in _save_user(client, csrf, users["buyer"], "").text
    db.expire_all()
    assert users["buyer"].approval_limit == Decimal("1000")
    _save_user(client, csrf, users["buyer"], "500")
    _save_user(client, csrf, users["hr"], "9000")
    db.expire_all()
    assert users["buyer"].approval_limit == Decimal("500") and users["hr"].approval_limit == Decimal("9000")


def test_REQ_003_admin_cannot_join_an_approval_group(client, db, users):
    """Requirement REQ-003: an admin cannot add themselves to a group, but can add someone else."""
    group = users["hr"].groups[0]
    members = [m.id for m in group.members]
    csrf = login(client, users["buyer"])
    data = {"csrf_token": csrf, "id": str(group.id), "name": group.name, "is_active": "on"}
    r = client.post("/admin/groups", data={**data, "member_ids": [*members, users["buyer"].id]}, follow_redirects=True)
    assert "another admin must make this change" in r.text
    db.expire_all()
    assert users["buyer"] not in group.members
    client.post("/admin/groups", data={**data, "member_ids": [*members, users["requestor"].id]})
    db.expire_all()
    assert users["requestor"] in group.members and users["buyer"] not in group.members


def test_REQ_003_new_group_cannot_include_the_creating_admin(client, db, users):
    """Requirement REQ-003: creating a group with oneself as a member is the same grant."""
    csrf = login(client, users["buyer"])
    r = client.post(
        "/admin/groups",
        data={"csrf_token": csrf, "name": "Spend", "member_ids": [users["buyer"].id]},
        follow_redirects=True,
    )
    assert "another admin must make this change" in r.text


def test_REQ_003_admin_cannot_put_themselves_on_a_routing_rule(client, db, users):
    """Requirement REQ-003: a routing rule naming the acting admin is refused and the old rules stay."""
    before = [
        (r.sequence, r.label) for r in db.scalars(select(RouteRule).where(RouteRule.cost_type == CostType.INDIRECT))
    ]
    csrf = login(client, users["buyer"])
    data = {
        "csrf_token": csrf,
        "cost_type": "indirect",
        "kind": [RouteKind.USER.value],
        "label": ["Me"],
        "target": [f"u:{users['buyer'].id}"],
    }
    r = client.post("/admin/routing/rules", data=data, follow_redirects=True)
    assert "another admin must make this change" in r.text
    db.expire_all()
    after = [
        (r.sequence, r.label) for r in db.scalars(select(RouteRule).where(RouteRule.cost_type == CostType.INDIRECT))
    ]
    assert after == before
    data["target"] = [f"u:{users['hr'].id}"]
    client.post("/admin/routing/rules", data=data)
    db.expire_all()
    rule = db.scalar(select(RouteRule).where(RouteRule.cost_type == CostType.INDIRECT))
    assert rule.user == users["hr"]
    assert db.scalar(select(AuditEvent).where(AuditEvent.action == "routing_changed")) is not None


def _ordered(db, users):
    from tests.test_lifecycle import ordered_request

    return ordered_request(db, users)  # users["buyer"] places the order


def test_REQ_004_orderer_cannot_record_receipt_for_the_requestor(db, users):
    """Requirement REQ-004: the admin who placed the order cannot record its receipt on the requestor's
    behalf; a different admin can, and the requestor always can."""
    from app import purchasing as pu

    req = _ordered(db, users)
    line = req.lines[0]
    with pytest.raises(wf.WorkflowError, match="You placed this order"):
        pu.record_receipt(db, req, users["buyer"], {line.id: Decimal("1")}, date.today(), on_behalf_reason="Away")
    assert not req.receipts
    pu.record_receipt(db, req, users["buyer2"], {line.id: Decimal("1")}, date.today(), on_behalf_reason="Away")
    assert len(req.receipts) == 1


def test_REQ_004_orderer_cannot_mark_an_invoice_paid(db, users):
    """Requirement REQ-004: the admin who placed the order cannot mark its invoice paid, but can record it."""
    from app import purchasing as pu
    from app.models import InvoiceStatus

    req = _ordered(db, users)
    inv = pu.add_invoice(db, req, users["buyer"], "INV-1", date.today(), req.final_order_amount)
    with pytest.raises(wf.WorkflowError, match="another admin must mark the invoice paid"):
        pu.set_invoice_status(db, req, inv, users["buyer"], InvoiceStatus.PAID, date.today(), "ACH")
    assert inv.status != InvoiceStatus.PAID
    pu.set_invoice_status(db, req, inv, users["finance"], InvoiceStatus.PAID, date.today(), "ACH")
    assert inv.status == InvoiceStatus.PAID


def test_REQ_004_request_with_no_order_audit_is_not_restricted(db, users):
    """Requirement REQ-004: history without an 'ordered' audit event (e.g. imported) restricts nobody."""
    from app.purchasing.common import placed_order

    req = _ordered(db, users)
    assert placed_order(db, req, users["buyer"]) and not placed_order(db, req, users["buyer2"])
    other = make_request(db, users["requestor"])
    assert not placed_order(db, other, users["buyer"])
