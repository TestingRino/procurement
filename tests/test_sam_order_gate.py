"""Order gate (REQ-024): SAM.gov results block ordering unless overridden with a reason (pilot)."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app import purchasing as pu
from app import workflow as wf
from app.models import AuditEvent, RequestStatus
from tests.conftest import csrf_of, login
from tests.test_lifecycle import approve_all, ready_to_order, vendor
from tests.test_workflow import make_request


def approved_with(db, users, **vendor_fields):
    req = make_request(db, users["requestor"])
    wf.submit(db, req, users["requestor"])
    approve_all(db, req, users)
    ready_to_order(db, req, vendor(db, **vendor_fields))
    return req


def order(db, req, users, reason="", override=False):
    wf.set_status(db, req, users["buyer"], RequestStatus.ORDERED, reason, override=override)


@pytest.mark.parametrize(
    "fields",
    [
        {"sam_result": "Flag", "sam_reasons": "1 active exclusion record(s)"},
        {"sam_result": "Review", "sam_reasons": "Registration expires in 12 days"},
        {"sam_excluded": True},
        {"sam_expires_on": date.today() - timedelta(days=1)},
    ],
)
def test_REQ_024_sam_results_block_ordering_without_override(db, users, fields):
    req = approved_with(db, users, **fields)
    assert pu.sam_problems(req) and pu.order_blockers(db, req)[0] == []
    with pytest.raises(wf.WorkflowError, match=r"order despite the SAM\.gov results"):
        order(db, req, users, reason="needed")
    with pytest.raises(wf.WorkflowError, match=r"SAM\.gov"):
        order(db, req, users, override=True)  # no reason
    assert req.status == RequestStatus.APPROVED


def test_REQ_024_override_with_reason_orders_and_is_audited(db, users):
    req = approved_with(db, users, sam_result="Flag", sam_reasons="1 active exclusion record(s)")
    order(db, req, users, reason="Sole source; contracting officer approved by email", override=True)
    assert req.status == RequestStatus.ORDERED
    event = db.scalar(select(AuditEvent).where(AuditEvent.action == "ordered_despite_sam"))
    assert event.request_id == req.id and event.details["reason"].startswith("Sole source")
    assert "Flag" in event.details["items"][0]


def test_REQ_024_override_does_not_cover_other_order_checks(db, users):
    req = approved_with(db, users, sam_result="Flag", sam_reasons="Registration status is Expired")
    req.payment_method = None
    with pytest.raises(wf.WorkflowError, match="payment method"):
        order(db, req, users, reason="pilot", override=True)


def test_REQ_024_clear_vendor_orders_without_override(db, users):
    req = approved_with(db, users, sam_result="Clear")
    assert pu.sam_problems(req) == []
    order(db, req, users)
    assert req.status == RequestStatus.ORDERED


def test_REQ_024_request_page_offers_the_override(client, db, users):
    req = approved_with(db, users, sam_result="Review", sam_reasons="No FAR/DFARS reps and certs on file")
    db.commit()
    login(client, users["buyer"])
    page = client.get(f"/requests/{req.id}").text
    assert "order despite the SAM.gov results" in page and "No FAR/DFARS reps and certs on file" in page
    r = client.post(
        f"/admin/requests/{req.id}/status",
        data={"csrf_token": csrf_of(page), "new_status": "ordered", "reason": "pilot run", "override": "on"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    db.expire_all()
    assert req.status == RequestStatus.ORDERED
