"""Scenario 1: a $12,000 Direct request through every role (request, approvals, Procurement with RFQ and
PO review, ordering, receipt, invoice, payment, close). The orderer can't also mark it paid."""

import json
import re
import sys

from drv import ScenarioError, Session, attach, forms, log, sign_in, status_of, today

APPROVERS = (
    "projlead@example.com",
    "proglead@example.com",
    "hr@example.com",
    "exec@example.com",
    "itsec@example.com",
    "itsec2@example.com",
)


def vendor_results(admin: Session) -> dict[str, tuple[int, str | None]]:
    """Vendor name -> (id, latest SAM.gov result) from the vendor register page."""
    html = admin.get("/admin/vendors").text
    out = {}
    for row in re.findall(r"<tr>(.*?)</tr>", html, re.S):
        vid = re.search(r"/admin/vendors/(\d+)/sam-check", row)
        name = re.search(r'name="name" value="([^"]+)"', row)
        res = re.search(r'class="badge st-\w+">(\w+)</span>', row)
        if vid and name:
            out[name.group(1).strip()] = (int(vid.group(1)), res.group(1) if res else None)
    return out


def create_request(riley: Session) -> int:
    f = riley.form("/requests/new", r"^/requests/new$")
    data = f.data(
        title="INTEG-1 three rugged laptops",
        cost_type="direct",
        project_id=f.options("project_id")[0][0],
        direct_account_id=next(v for v, t in f.options("direct_account_id") if "OTHER" not in t),
        location_id=f.options("location_id")[0][0],
        category_id=f.option("category_id", "Equipment (non-IT)"),
        competition_type="competed",
        quotes_received="3",
        need_by_date=today(30),
        line_description=["Rugged laptop"],
        line_part_number=["RL-14"],
        line_vendor=["CDW Government"],
        line_quantity=["3"],
        line_unit_price=["4,000.00"],
        line_url=["https://example.com/rl14"],
        line_notes=[""],
        line_unit_of_measure=["EA"],
        shipping="",
        sales_tax="",
        action="submit",
    )
    r = riley.c.post("/requests/new", data=data)
    if r.status_code != 303:
        errors = re.findall(r"class=.error[^>]*>([^<]+)", r.text)[:5]
        raise ScenarioError(f"create request: HTTP {r.status_code}: {errors}")
    rid = int(re.search(r"/requests/(\d+)", r.headers["location"]).group(1))
    log(who=riley.who, step="created request", http=303, flash=[], request=rid)
    return rid


def submit_for_approval(riley: Session, rid: int) -> None:
    """Submit, choosing the first person offered for each group step."""
    form = riley.form(f"/requests/{rid}/submit", rf"/requests/{rid}/submit$")
    picks = {n: form.options(n)[0][0] for n in form.raw["selects"] if n.startswith("step_")}
    riley.submit(
        f"/requests/{rid}/submit", rf"/requests/{rid}/submit$", "submit for approval", action="submit", **picks
    )


def approve_all(approvers: list[Session], rid: int) -> list[str]:
    """Whoever has the Approve form for a step approves it, until no one has one."""
    page, approved_by = f"/requests/{rid}", []
    for _ in range(12):
        for s in approvers:
            r = s.c.get(page)  # people outside the request get 404
            if r.status_code == 200 and any(
                re.search(rf"/requests/{rid}/steps/\d+/decide", x.action) for x in forms(r.text)
            ):
                s.submit(
                    page,
                    rf"/requests/{rid}/steps/\d+/decide",
                    "approve step",
                    decision="approve",
                    comment="integration test",
                )
                approved_by.append(s.who)
                break
        else:
            break
    return approved_by


def choose_clear_vendor(bailey: Session, rid: int) -> None:
    """Accept the request, check every vendor in SAM.gov and choose one whose result is Clear."""
    bailey.submit(f"/requests/{rid}", rf"/admin/requests/{rid}/accept", "accept (PR number)")
    if "Cedar Ridge Machining" not in vendor_results(bailey):
        new = next(
            f
            for f in forms(bailey.get("/admin/vendors").text)
            if f.action == "/admin/vendors" and f.data().get("id") == [""]
        )
        new_vendor = new.data(name="Cedar Ridge Machining", uei="DEMO00000001", business_size="SB", is_active="on")
        bailey.post("/admin/vendors", new_vendor, step="add vendor Cedar Ridge Machining")
    for name, (vid, _) in vendor_results(bailey).items():
        bailey.submit("/admin/vendors", rf"/admin/vendors/{vid}/sam-check$", f"Check SAM.gov: {name}", ok=None)
    results = vendor_results(bailey)
    log(who=bailey.who, step="vendor results", http=200, flash=[], results=results)
    clear = next((vid for vid, res in results.values() if res == "Clear"), None)
    if clear is None:
        raise ScenarioError(f"no Clear vendor: {results}")
    bailey.submit(f"/requests/{rid}", rf"/admin/requests/{rid}/vendor", "choose vendor", vendor_id=clear)


def rfq_and_quotes(bailey: Session, rid: int) -> None:
    page = f"/requests/{rid}"
    bailey.submit(page, rf"/admin/requests/{rid}/rfq-number", "get RFQ number")
    bailey.submit(page, rf"/admin/requests/{rid}/rfq$", "record RFQ sent", issued=today(), due=today(7))
    for vendor, amount in (("CDW Government", "12,000.00"), ("Insight Public Sector", "12,600.00")):
        quote = {"vendor_name": vendor, "amount": amount, "received_on": today()}
        bailey.submit(page, rf"/admin/requests/{rid}/quotes$", f"quote {vendor}", **quote)
    q = bailey.form(page, rf"/admin/requests/{rid}/quotes/select")
    bailey.submit(
        page,
        rf"/admin/requests/{rid}/quotes/select",
        "select quote",
        quote_id=q.options("quote_id")[0][0],
        confirmed_by="Pat ProjectLead",
        confirmed_on=today(),
    )


def po_and_order(bailey: Session, blake: Session, rid: int) -> None:
    """PO number, review by another Procurement Management member, order details, then Ordered."""
    page, edit = f"/requests/{rid}", f"/admin/requests/{rid}/edit"
    bailey.submit(page, rf"/admin/requests/{rid}/po-number", "get PO number")
    bailey.submit(page, rf"/admin/requests/{rid}/po-review", "send draft PO for review")
    blake.submit(page, rf"/admin/requests/{rid}/po-decision", "approve PO", decision="approve", comment="ok")
    amount = bailey.form(edit, rf"{edit}$").data()["final_order_amount"][0] or "12000"
    bailey.submit(
        edit,
        rf"{edit}$",
        "order details",
        payment_method="invoice",
        flowdowns_confirmed="on",
        price_reasonableness="Two quotes compared; lowest selected.",
        reason="integration test",
        final_order_amount=amount,
    )
    bailey.submit(page, rf"/admin/requests/{rid}/status", "move to Ordered", new_status="ordered", reason="PO sent")
    if status_of(bailey.get(page).text) != "ordered":
        raise ScenarioError("not ordered")
    bailey.submit(page, rf"/admin/requests/{rid}/po-executed", "PO executed", executed_on=today())


def receive_and_pay(riley: Session, bailey: Session, frankie: Session, rid: int) -> None:
    """The requestor receives; finance adds the invoice and pays it; the orderer is refused 'paid'."""
    page, status = f"/requests/{rid}", rf"/admin/requests/{rid}/invoices/\d+/status"
    receipt = riley.form(page, rf"/requests/{rid}/receipts")
    qty = {n: "3" for n, _ in receipt.raw["fields"] if n.startswith("qty_")}
    riley.submit(page, rf"/requests/{rid}/receipts", "confirm receipt", received_on=today(), **qty)
    invoice = {"invoice_number": "INV-INTEG-1", "invoice_date": today(), "amount": "12,000.00"}
    frankie.submit(page, rf"/admin/requests/{rid}/invoices$", "add invoice", **invoice)
    paid = {"status": "paid", "paid_on": today(), "reference": "ACH-1"}
    bailey.submit(page, status, "orderer marks paid (must be refused)", ok=False, **paid)
    frankie.submit(page, status, "finance marks paid", **paid)


def close_out(riley: Session, bailey: Session, frankie: Session, rid: int) -> tuple[str, bytes]:
    page = f"/requests/{rid}"
    for cat in ("Executed PO", "Invoice"):
        attach(bailey, rid, cat)
    a = riley.form(page, rf"/requests/{rid}/assets")
    riley.submit(
        page,
        rf"/requests/{rid}/assets",
        "record asset tags",
        line_item_id=a.options("line_item_id")[0][0],
        location="Bldg 1 room 101",
        items="ST-1, RL-SN-1\nST-2, RL-SN-2\nST-3, RL-SN-3",
    )
    frankie.submit(page, rf"/admin/requests/{rid}/status", "finance closes", new_status="closed", reason="done")
    return status_of(frankie.get(page).text), frankie.get(f"/admin/requests/{rid}/audit.zip").content


def main() -> dict:
    riley, bailey, blake, frankie = (
        sign_in(e) for e in ("requestor@example.com", "buyer@example.com", "buyer2@example.com", "finance@example.com")
    )
    approvers = [sign_in(e) for e in APPROVERS] + [frankie, blake, bailey]
    rid = create_request(riley)
    submit_for_approval(riley, rid)
    approved_by = approve_all(approvers, rid)
    if (st := status_of(riley.get(f"/requests/{rid}").text)) != "approved":
        raise ScenarioError(f"after approvals status is {st}; approved by {approved_by}")
    choose_clear_vendor(bailey, rid)
    for cat in ("SAM entity report", "SAM exclusions report", "Size and socio form", "RFQ", "Purchase order"):
        attach(bailey, rid, cat)
    rfq_and_quotes(bailey, rid)
    po_and_order(bailey, blake, rid)
    receive_and_pay(riley, bailey, frankie, rid)
    final, audit_zip = close_out(riley, bailey, frankie, rid)
    if final != "closed" or not audit_zip.startswith(b"PK"):
        raise ScenarioError(f"final status {final}; audit zip starts {audit_zip[:20]!r}")
    return {"request": rid, "approved_by": approved_by, "final": final, "audit_zip_bytes": len(audit_zip)}


if __name__ == "__main__":
    try:
        print("PASS", json.dumps(main()))
    except ScenarioError as e:
        print("FAIL", e)
        sys.exit(1)
