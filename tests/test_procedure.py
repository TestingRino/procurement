"""The Procurement procedure (HR steps 1-19): approver choice, PR number on acceptance, vendor vetting,
RFQ and quotes, PO number and Procurement Management review, logs export and import."""

from __future__ import annotations

import io
import re
from datetime import date, timedelta
from decimal import Decimal

import pytest
from openpyxl import load_workbook
from sqlalchemy import select

from app import history_import as hi
from app import purchasing as pu
from app import workflow as wf
from app.logs import PR_LOG_HEADERS, build_workbook
from app.models import CompetitionType, CostType, OutboxMessage, RequestStatus, StepState
from tests.conftest import login
from tests.test_lifecycle import approve_all, attach, ready_to_order, vendor
from tests.test_web import web_submit
from tests.test_workflow import make_request

D = Decimal


def approved(db, users, cost_type=CostType.DIRECT, amount="100.00", **kw):
    req = make_request(db, users["requestor"], cost_type, amount=amount)
    for k, v in kw.items():
        setattr(req, k, v)
    wf.submit(db, req, users["requestor"])
    if cost_type == CostType.DIRECT:
        approve_all(db, req, users)
    else:
        for who in ("hr", "finance", "exec"):
            step = next((s for s in req.current_steps if s.state == StepState.PENDING), None)
            if step is None:
                break
            wf.decide(db, req, step, users[who], "approve", "")
    assert req.status == RequestStatus.APPROVED
    return req


def mail_to(db, addr):
    return [m.subject for m in db.scalars(select(OutboxMessage).where(OutboxMessage.to_addr == addr))]


# ------------------------------------------------------------------ steps 1-5


def test_requestor_chooses_who_in_each_group(db, users):
    req = make_request(db, users["requestor"], CostType.INDIRECT)
    preview = wf.chain_preview(db, req)
    hr_pos = next(i for i, (s, _o) in enumerate(preview) if s.group and s.group.name == "HR / Executive")
    assert {u.email for u in preview[hr_pos][1]} >= {"hr@example.com", "exec@example.com"}
    assert req.approval_round == 0 and not req.steps, "preview saves nothing"
    wf.submit(db, req, users["requestor"], {hr_pos: users["exec"].id})
    step = next(s for s in req.current_steps if s.label == preview[hr_pos][0].label)
    assert step.user == users["exec"] and step.group is not None and step.state == StepState.PENDING
    assert wf.can_decide(req, step, users["hr"])[0] is False, "only the chosen person"
    assert wf.can_decide(req, step, users["exec"])[0] is True
    assert mail_to(db, "exec@example.com") and not any("Approval needed" in s for s in mail_to(db, "hr@example.com"))


def test_choice_must_be_an_eligible_member(db, users):
    req = make_request(db, users["requestor"], CostType.INDIRECT)
    hr_pos = next(
        i for i, (s, _o) in enumerate(wf.chain_preview(db, req)) if s.group and s.group.name == "HR / Executive"
    )
    with pytest.raises(wf.WorkflowError, match="Choose someone"):
        wf.submit(db, req, users["requestor"], {hr_pos: users["buyer"].id})
    with pytest.raises(wf.WorkflowError, match="Choose someone"):
        wf.submit(db, req, users["requestor"], {hr_pos: users["requestor"].id})  # no self-approval


def test_web_submit_requires_a_choice_for_group_steps(client, db, users):
    req = make_request(db, users["requestor"], CostType.INDIRECT)
    db.commit()
    csrf = login(client, users["requestor"])
    page = client.get(f"/requests/{req.id}/submit").text
    assert "Choose approvers" not in page and 'name="step_' in page and "HR / Executive" in page
    r = client.post(f"/requests/{req.id}/submit", data={"csrf_token": csrf}, follow_redirects=False)
    assert r.headers["location"].endswith("/submit")
    db.expire_all()
    assert db.get(type(req), req.id).status == RequestStatus.DRAFT
    assert web_submit(client, csrf, req.id).status_code == 303
    db.expire_all()
    assert db.get(type(req), req.id).status == RequestStatus.IN_APPROVAL


def test_no_pr_number_until_accepted_and_mailbox_told(db, users):
    wf.get_app_settings(db).procurement_mailbox = "pr@example.com"
    req = approved(db, users)
    assert req.pr_number is None and req.ref == f"Request #{req.id}"
    assert any(s.startswith("Approved, ready for Procurement") for s in mail_to(db, "pr@example.com"))
    assert "A Procurement Rep must accept" in " ".join(pu.order_problems(db, req))
    assert pu.stage(db, req) == "Waiting for Rep"


# ------------------------------------------------------------------ step 6


def test_rep_accepts_assigns_next_number_and_becomes_rep(db, users):
    req = approved(db, users)
    with pytest.raises(wf.WorkflowError, match="Procurement Rep"):
        pu.accept(db, req, users["finance"])  # finance admin is not a procurement admin
    pu.accept(db, req, users["buyer"])
    assert re.fullmatch(r"\d{3}-\d{2}", req.pr_number) and req.buyer == users["buyer"] and req.accepted_at
    assert any(s.startswith(f"PR {req.pr_number} assigned") for s in mail_to(db, users["requestor"].email))
    with pytest.raises(wf.WorkflowError):
        pu.accept(db, req, users["buyer"])  # only once


def test_rep_can_pick_the_number_but_not_reuse_one(db, users):
    a, b = approved(db, users), approved(db, users)
    pu.accept(db, a, users["buyer"], "050-27")
    assert a.pr_number == "050-27"
    with pytest.raises(wf.WorkflowError, match="already used"):
        pu.accept(db, b, users["buyer"], "050-27")
    with pytest.raises(wf.WorkflowError, match="look like"):
        pu.accept(db, b, users["buyer"], "PR-7")


def test_rep_returns_inaccurate_pr(db, users):
    req = approved(db, users)
    with pytest.raises(wf.WorkflowError, match="what needs fixing"):
        pu.return_to_requestor(db, req, users["buyer"], "")
    pu.return_to_requestor(db, req, users["buyer"], "Wrong account")
    assert req.status == RequestStatus.RETURNED and req.pr_number is None
    assert any("returned by Procurement" in s for s in mail_to(db, users["requestor"].email))


# ------------------------------------------------------------------ step 8


def test_vendor_vetting_documents_and_sam_expiry(db, users):
    req = approved(db, users)
    pu.accept(db, req, users["buyer"])
    req.vendor_record = vendor(db, sam_expires_on=date.today() - timedelta(days=1))
    probs = " ".join(pu.order_problems(db, req))
    assert "'SAM entity report', 'SAM exclusions report', 'Size and socio form'" in probs
    assert "registration expired" in probs
    assert any("new vendor" in a for a in pu.order_advice(db, req)), "W-9 / Vendor profile suggested"
    req.vendor_record.sam_expires_on = date.today() + timedelta(days=90)
    for c in ("SAM entity report", "SAM exclusions report", "Size and socio form"):
        attach(db, req, c)
    probs = " ".join(pu.order_problems(db, req))
    assert "due diligence" not in probs and "expired" not in probs


# ------------------------------------------------------------------ steps 9-12


@pytest.mark.parametrize(
    ("ct", "amount", "comp", "needed"),
    [
        (CostType.DIRECT, "5000.00", CompetitionType.COMPETED, True),
        (CostType.DIRECT, "4999.99", CompetitionType.COMPETED, False),
        (CostType.INDIRECT, "9999.99", CompetitionType.COMPETED, False),
        (CostType.INDIRECT, "10000.00", CompetitionType.COMPETED, True),
        (CostType.DIRECT, "50000.00", CompetitionType.SOLE_SOURCE, False),
        (CostType.DIRECT, "50000.00", CompetitionType.EXISTING_AGREEMENT, False),
    ],
)
def test_rfq_thresholds(db, users, ct, amount, comp, needed):
    req = make_request(db, users["requestor"], ct, amount=amount)
    req.competition_type = comp
    req.sole_source_justification = (
        "Only this vendor makes the part we need." if comp == CompetitionType.SOLE_SOURCE else ""
    )
    assert pu.rfq_required(db, req) is needed


def test_rfq_quotes_and_technical_lead_selection(db, users):
    req = approved(db, users, amount="7500.00")
    pu.accept(db, req, users["buyer"])
    assert pu.rfq_required(db, req) and "RFQ is needed" in " ".join(pu.order_problems(db, req))
    pu.assign_rfq_number(db, req, users["buyer"])
    assert re.fullmatch(r"20\d\d-001", req.rfq_number)
    with pytest.raises(wf.WorkflowError, match="can't be due before"):
        pu.update_rfq(db, req, users["buyer"], date.today(), date.today() - timedelta(days=1))
    pu.update_rfq(db, req, users["buyer"], date.today() - timedelta(days=5), date.today())
    a = pu.add_quote(db, req, users["buyer"], "Vendor A", D("7400.00"), date.today())
    pu.add_quote(db, req, users["buyer"], "Vendor B", D("7600.00"), date.today())
    assert pu.stage(db, req) == "Quotes in"
    with pytest.raises(wf.WorkflowError, match="Technical Lead"):
        pu.select_quote(db, req, users["buyer"], a.id, "", None)
    pu.select_quote(db, req, users["buyer"], a.id, "Taylor Kelley", None)
    assert [q.selected for q in req.quotes] == [True, False] and req.final_order_amount == D("7400.00")
    probs = " ".join(pu.order_problems(db, req))
    assert "Attach the RFQ" in probs and "quotes received" not in probs


# ------------------------------------------------------------------ steps 12-15


def test_po_review_by_procurement_management_then_executed(db, users):
    req = approved(
        db,
        users,
        amount="12000.00",
        competition_type=CompetitionType.SOLE_SOURCE,
        sole_source_justification="Only Framework parts fit the existing fleet of laptops.",
    )
    pu.accept(db, req, users["buyer"])
    assert pu.po_required(db, req) and not pu.rfq_required(db, req)
    pu.assign_po_number(db, req, users["buyer"])
    assert re.fullmatch(r"20\d\d-001", req.po_number)
    with pytest.raises(wf.WorkflowError, match="Attach the draft PO"):
        pu.submit_po_for_review(db, req, users["buyer"])
    attach(db, req, "Purchase order")
    pu.submit_po_for_review(db, req, users["buyer"])
    assert req.po_review_state == "pending" and pu.stage(db, req) == "PO in review"
    assert any(s.startswith("PO review needed") for s in mail_to(db, "buyer2@example.com"))
    with pytest.raises(wf.WorkflowError, match="other than the Rep"):
        pu.review_po(db, req, users["buyer"], "approve", "")  # can't approve your own PO
    with pytest.raises(wf.WorkflowError, match="what needs changing"):
        pu.review_po(db, req, users["buyer2"], "return", "")
    pu.review_po(db, req, users["buyer2"], "approve", "Looks right")
    assert req.po_review_state == "approved" and req.po_reviewed_by == users["buyer2"]

    ready_to_order(db, req)
    wf.set_status(db, req, users["buyer"], RequestStatus.ORDERED, "")
    assert req.po_sent_on == date.today()
    pu.record_receipt(db, req, users["requestor"], {li.id: li.quantity for li in req.lines}, date.today())
    assert "fully executed" in " ".join(pu.closeout_problems(db, req))
    attach(db, req, "Executed PO")
    pu.record_po_executed(db, req, users["buyer"], date.today())
    assert "fully executed" not in " ".join(pu.closeout_problems(db, req))


def test_no_po_under_threshold_needs_order_method(db, users):
    req = approved(db, users, amount="900.00")
    pu.accept(db, req, users["buyer"])
    assert not pu.po_required(db, req)
    assert "how it will be ordered" in " ".join(pu.order_problems(db, req))
    req.order_method = "Online"
    assert "how it will be ordered" not in " ".join(pu.order_problems(db, req))


# ------------------------------------------------------------------ steps 16-19 and logs


def test_receipt_goes_to_mailbox(db, users):
    wf.get_app_settings(db).procurement_mailbox = "pr@example.com"
    req = approved(db, users)
    ready_to_order(db, req)
    req.order_method = "Online"
    wf.set_status(db, req, users["buyer"], RequestStatus.ORDERED, "")
    pu.record_receipt(db, req, users["requestor"], {li.id: li.quantity for li in req.lines}, date.today())
    assert any(s.startswith("Received:") for s in mail_to(db, "pr@example.com"))


def test_logs_workbook_round_trips_through_pr_log_import(db, users):
    req = approved(db, users)
    pu.accept(db, req, users["buyer"], "007-27")
    req.title = "=cmd|' /C calc'!A0"
    data = build_workbook(db)
    wb = load_workbook(io.BytesIO(data))
    assert wb.sheetnames == ["FY27", "RFQ Log", "PO Log", "Receiving", "Vendor register"]
    ws = wb["FY27"]
    assert [c.value for c in ws[2]] == PR_LOG_HEADERS
    assert ws["A3"].value == "007-27" and ws["C3"].value == "Requestor, Riley"
    assert str(ws["J3"].value).startswith("'="), "formula injection neutralised"
    rows = hi.read_pr_log("logs.xlsx", data)
    plan = hi.plan_pr_log(db, rows)
    assert [c.details for c in plan.changes] == [["Already in the tracker."]]


def test_pr_log_with_yearly_sheets_imports_all_and_sets_po_counter(db, users):
    from openpyxl import Workbook

    wb = Workbook()
    wb.remove(wb.active)
    wb.create_sheet("Instructions").append(["How to use this log"])
    for fy, rows in (
        (
            "FY26",
            [
                [
                    "010-26",
                    "7/10/25",
                    "Lee, Jordan",
                    300,
                    "2026-004",
                    300,
                    0,
                    "Amazon",
                    "LB",
                    "Cables",
                    None,
                    None,
                    "7150-300-300",
                    "7/20/25",
                    "Done",
                    "Online",
                    "",
                    "Pritt",
                ]
            ],
        ),
        (
            "FY27",
            [
                [
                    "003-27",
                    "7/8/26",
                    "Patel, Sam",
                    15000,
                    "2027-012",
                    15000,
                    0,
                    "CDW",
                    "SB; WOSB",
                    "Switches",
                    None,
                    None,
                    "7150-300-300",
                    "",
                    "Ordered",
                    "PO Form",
                    "",
                    "Pritt",
                ]
            ],
        ),
    ):
        ws = wb.create_sheet(fy)
        ws.append(["STEPHENSON STELLAR CORPORATION"])
        ws.append(PR_LOG_HEADERS)
        for r in rows:
            ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    rows = hi.read_pr_log("PR LOG.xlsx", buf.getvalue())
    hi.apply_pr_log(db, rows, users["buyer"], "PR LOG.xlsx")
    from app.models import NumberCounter, PurchaseRequest

    got = {r.pr_number: r.business_size for r in db.scalars(select(PurchaseRequest))}
    assert got == {"010-26": "LB", "003-27": "SB; WOSB"}
    assert db.get(NumberCounter, ("po", 2027)).next_value == 13, "new POs continue after 2027-012"


def test_small_business_total_counts_combined_codes(db, users):
    from app.reports import build

    req = approved(db, users, amount="1000.00")
    ready_to_order(db, req)
    req.order_method = "Online"
    req.vendor_record.business_size = "SB; WOSB"
    wf.set_status(db, req, users["buyer"], RequestStatus.ORDERED, "")
    r = build(db, wf.fiscal_year(wf.now(), 7))
    assert r["small_total"] == D("1000.00")


def test_procedure_settings_page(client, db, users):
    csrf = login(client, users["buyer"])
    r = client.post(
        "/admin/routing/procedure",
        data={
            "csrf_token": csrf,
            "procurement_mailbox": "pr@stephensonstellar.org",
            "rfq_direct_threshold": "5,000",
            "rfq_indirect_threshold": "10000",
            "po_threshold": "10000",
            "po_review_group_id": "",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    db.expire_all()
    s = wf.get_app_settings(db)
    assert s.procurement_mailbox == "pr@stephensonstellar.org" and s.rfq_direct_threshold == D("5000")
    assert s.po_review_group_id is None
    client.post("/admin/routing/procedure", data={"csrf_token": csrf, "procurement_mailbox": "not an address"})
    db.expire_all()
    assert wf.get_app_settings(db).procurement_mailbox == "pr@stephensonstellar.org"
    assert client.get("/admin/queue").status_code == 200
    assert client.get("/admin/export/procurement-logs.xlsx").status_code == 200
