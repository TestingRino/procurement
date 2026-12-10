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


# ------------------------------------------------------------------ every path that gains the actor


def _group_with_admin(db, users, name="Spend", active=True):
    from app.models import ApprovalGroup

    g = ApprovalGroup(name=name, is_active=active, members=[users["buyer"], users["hr"]])
    db.add(g)
    db.commit()
    return g


def _refused(r) -> bool:
    return "another admin must make this change" in r.text


def test_REQ_005_group_rule_with_the_admin_as_member_is_refused(client, db, users):
    """Requirement REQ-005: routing to a group the acting admin belongs to is the same self-grant."""
    g = _group_with_admin(db, users)
    csrf = login(client, users["buyer"])
    data = {"csrf_token": csrf, "cost_type": "indirect", "kind": ["group"], "label": ["Spend"], "target": [f"g:{g.id}"]}
    assert _refused(client.post("/admin/routing/rules", data=data, follow_redirects=True))
    data["target"] = [f"g:{users['hr'].groups[0].id}"]  # a group the admin is not in
    assert not _refused(client.post("/admin/routing/rules", data=data, follow_redirects=True))


def test_REQ_005_threshold_group_with_the_admin_as_member_is_refused(client, db, users):
    """Requirement REQ-005: the over-threshold step may not be pointed at the admin's own group."""
    g = _group_with_admin(db, users)
    s = wf.get_app_settings(db)
    csrf = login(client, users["buyer"])
    data = {
        "csrf_token": csrf,
        "threshold_amount": "5000",
        "threshold_group_id": str(g.id),
        "fiscal_year_start_month": "7",
        "overrun_tolerance_pct": "15",
        "price_analysis_threshold": "",
        "sam_check_max_age_days": "30",
    }
    assert _refused(client.post("/admin/routing/threshold", data=data, follow_redirects=True))
    db.expire_all()
    assert s.threshold_group_id != g.id
    data["threshold_group_id"] = str(users["hr"].groups[0].id)
    assert not _refused(client.post("/admin/routing/threshold", data=data, follow_redirects=True))


def test_REQ_005_po_review_group_with_the_admin_as_member_is_refused(client, db, users):
    """Requirement REQ-005: the PO review group may not be set to the admin's own group."""
    g = _group_with_admin(db, users)
    csrf = login(client, users["buyer"])
    data = {"csrf_token": csrf, "po_review_group_id": str(g.id), "procurement_mailbox": ""}
    assert _refused(client.post("/admin/routing/procedure", data=data, follow_redirects=True))
    db.expire_all()
    assert wf.get_app_settings(db).po_review_group_id != g.id


def test_REQ_005_category_review_group_with_the_admin_as_member_is_refused(client, db, users):
    """Requirement REQ-005: a category's review step may not be pointed at the admin's own group."""
    from app.models import PurchaseCategory

    g = _group_with_admin(db, users)
    cat = db.scalar(select(PurchaseCategory))
    csrf = login(client, users["buyer"])
    data = {"csrf_token": csrf, "id": str(cat.id), "name": cat.name, "review_group_id": str(g.id), "is_active": "on"}
    assert _refused(client.post("/admin/categories", data=data, follow_redirects=True))
    db.expire_all()
    assert cat.review_group_id != g.id


def test_REQ_005_reactivating_a_group_the_admin_belongs_to_is_refused(client, db, users):
    """Requirement REQ-005: bringing an inactive group the admin is in back into use is refused."""
    g = _group_with_admin(db, users, active=False)
    csrf = login(client, users["buyer"])
    data = {"csrf_token": csrf, "id": str(g.id), "name": g.name, "is_active": "on", "member_ids": [users["buyer"].id]}
    assert _refused(client.post("/admin/groups", data=data, follow_redirects=True))
    db.expire_all()
    assert g.is_active is False


def test_REQ_005_admin_cannot_make_themselves_project_lead(client, db, users):
    """Requirement REQ-005: naming oneself project or program lead adds an approval step, so it is refused."""
    from app.models import Project

    p = db.scalar(select(Project))
    lead = p.project_lead_id
    csrf = login(client, users["buyer"])
    data = {"csrf_token": csrf, "id": str(p.id), "name": p.name, "number": p.number, "is_active": "on"}
    r = client.post("/admin/projects", data={**data, "project_lead_id": str(users["buyer"].id)}, follow_redirects=True)
    assert _refused(r)
    r = client.post("/admin/projects", data={**data, "program_lead_id": str(users["buyer"].id)}, follow_redirects=True)
    assert _refused(r)
    db.expire_all()
    assert p.project_lead_id == lead
    ok = client.post("/admin/projects", data={**data, "project_lead_id": str(users["hr"].id)}, follow_redirects=True)
    assert not _refused(ok)


# ------------------------------------------------------------------ proxy identity


def _proxy(db, users, actor):
    """A local account whose temporary password `actor` set (so the actor can sign in as it)."""
    from app.auth import set_local_password

    assert not set_local_password(db, users["requestor"], "Correct-Horse-Battery-9", actor=actor, temporary=True)
    db.commit()
    return users["requestor"]


def test_REQ_006_no_authority_for_an_account_whose_password_the_admin_set(client, db, users):
    """Requirement REQ-006: delegation, group membership, routing, lead and limit grants to an account
    whose temporary password the acting admin set are refused; another admin may grant them."""
    proxy = _proxy(db, users, users["buyer"])
    proxy.approval_limit = Decimal("100")
    db.commit()
    csrf = login(client, users["buyer"])
    refusals = [
        client.post(
            f"/admin/users/{users['hr'].id}/delegation",
            data={"csrf_token": csrf, "delegate_id": str(proxy.id), "until": TOMORROW.isoformat()},
            follow_redirects=True,
        ),
        client.post(
            "/admin/groups",
            data={"csrf_token": csrf, "name": "Spend", "member_ids": [proxy.id]},
            follow_redirects=True,
        ),
        client.post(
            "/admin/routing/rules",
            data={
                "csrf_token": csrf,
                "cost_type": "indirect",
                "kind": ["user"],
                "label": ["X"],
                "target": [f"u:{proxy.id}"],
            },
            follow_redirects=True,
        ),
        _save_user(client, csrf, proxy, "99999"),
    ]
    assert all("temporary password" in r.text for r in refusals)
    db.expire_all()
    assert users["hr"].delegate is None and proxy.approval_limit == Decimal("100")


def test_REQ_006_another_admin_may_grant_authority_to_that_account(client, db, users):
    """Requirement REQ-006: the restriction is on the admin who holds the password, not the account."""
    proxy = _proxy(db, users, users["buyer"])
    csrf = login(client, users["finance"])
    r = client.post(
        f"/admin/users/{users['hr'].id}/delegation",
        data={"csrf_token": csrf, "delegate_id": str(proxy.id), "until": TOMORROW.isoformat()},
        follow_redirects=True,
    )
    assert "temporary password" not in r.text
    db.expire_all()
    assert users["hr"].delegate == proxy


def test_REQ_006_restriction_survives_the_password_change_and_an_email_change(db, users):
    """Requirement REQ-006: the admin who set the password can sign in, change it and clear the flag, so the
    restriction rests on the audit trail (by account id), not on must_change_password or the email."""
    from app.auth import set_local_password
    from app.authority import check_grantee, check_roles

    proxy = _proxy(db, users, users["buyer"])
    with pytest.raises(wf.WorkflowError, match="temporary password"):
        check_grantee(db, users["buyer"], proxy)
    with pytest.raises(wf.WorkflowError, match="temporary password"):
        check_roles(db, users["buyer"], proxy, "finance_admin")
    check_roles(db, users["buyer"], proxy, "")  # no new role: nothing granted
    set_local_password(db, proxy, "Another-Long-Passphrase-7", actor=proxy, temporary=False)
    assert proxy.must_change_password is False
    proxy.email = "someone.else@example.com"
    with pytest.raises(wf.WorkflowError, match="temporary password"):
        check_grantee(db, users["buyer"], proxy)


def test_REQ_006_a_longer_or_reused_email_does_not_match_a_different_account(db, users):
    """Requirement REQ-006: events name the account by id, so an account whose email contains another's, or
    that later takes the email, is not mistaken for it; another admin is never restricted."""
    from app.authority import check_grantee

    proxy = _proxy(db, users, users["buyer"])
    other = users["hr"]
    other.email = "x" + proxy.email  # contains the proxy's address as a substring
    check_grantee(db, users["buyer"], other)
    check_grantee(db, users["finance"], proxy)


def test_REQ_006_older_events_without_an_account_id_fail_closed(db, users):
    """Requirement REQ-006: password_set events recorded before ids were stored are matched on the email in their
    summary, which can only over-match, so the admin stays restricted."""
    from app.authority import check_grantee

    target = users["requestor"]
    wf.audit(db, None, users["buyer"], "password_set", f"Local password for {target.email} set by an admin (temporary)")
    db.commit()
    with pytest.raises(wf.WorkflowError, match="temporary password"):
        check_grantee(db, users["buyer"], target)
    check_grantee(db, users["finance"], target)


def test_REQ_005_threshold_check_runs_on_every_save_not_only_on_a_change(client, db, users):
    """Requirement REQ-005: an admin cannot clear the threshold and set it back with the same group, nor keep
    saving a threshold whose group they joined after it was assigned."""
    g = _group_with_admin(db, users)
    s = wf.get_app_settings(db)
    s.threshold_amount, s.threshold_group_id = Decimal("5000"), g.id  # assigned before the actor joined
    db.commit()
    csrf = login(client, users["buyer"])
    data = {
        "csrf_token": csrf,
        "threshold_amount": "5000",
        "threshold_group_id": str(g.id),
        "fiscal_year_start_month": "7",
        "overrun_tolerance_pct": "15",
        "price_analysis_threshold": "",
        "sam_check_max_age_days": "30",
    }
    assert _refused(client.post("/admin/routing/threshold", data=data, follow_redirects=True))
    cleared = {**data, "threshold_amount": ""}
    client.post("/admin/routing/threshold", data=cleared, follow_redirects=True)  # no amount: no step, allowed
    assert _refused(client.post("/admin/routing/threshold", data=data, follow_redirects=True))
