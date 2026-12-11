"""Scenario 3: the SAM.gov vendor register in demo mode, through the web pages.

Vendors with Clear, Review (expires in 18 days) and Flag (active exclusion) results; filters; history and
evidence downloads; settings validation; the order gate refuses a Flag vendor and the pilot override
orders with a reason; requestors can't open the register; the export carries the Vendor register sheet."""

import io
import json
import re
import sys

from drv import ScenarioError, Session, approve_as, attach, forms, sign_in, status_of
from openpyxl import load_workbook
from s1_lifecycle import vendor_results
from s2_separation import new_request

VENDORS = {
    "Cedar Ridge Machining": ("DEMO00000001", "Clear"),
    "Harbor Point Logistics": ("DEMO00000002", "Review"),
    "Summit Electronics Supply": ("DEMO00000004", "Flag"),
}


def check_vendors(bailey: Session) -> dict[str, tuple[int, str | None]]:
    have = vendor_results(bailey)
    for name, (uei, _) in VENDORS.items():
        if name not in have:
            vendors = forms(bailey.get("/admin/vendors").text)
            new = next(f for f in vendors if f.action == "/admin/vendors" and f.data().get("id") == [""])
            fields = new.data(name=name, uei=uei, business_size="SB", is_active="on")
            bailey.post("/admin/vendors", fields, step=f"add vendor {name}")
    have = vendor_results(bailey)
    for name in VENDORS:
        check = rf"/admin/vendors/{have[name][0]}/sam-check$"
        bailey.submit("/admin/vendors", check, f"Check SAM.gov: {name}", ok=None)
    have = vendor_results(bailey)
    got = {n: have[n][1] for n in VENDORS}
    if got != {n: r for n, (_, r) in VENDORS.items()}:
        raise ScenarioError(f"results {got}")
    for show, expect in (("flag", "Summit Electronics Supply"), ("review", "Harbor Point Logistics")):
        names = re.findall(r'name="name" value="([^"]+)"', bailey.get(f"/admin/vendors?show={show}").text)
        if expect not in names or "Cedar Ridge Machining" in names:
            raise ScenarioError(f"filter {show}: {names}")
    return have


def evidence_links(bailey: Session, vid: int) -> list[str]:
    """Every evidence file on the vendor's history downloads as an attachment; an unknown one is 404."""
    hist = bailey.get(f"/admin/vendors/{vid}").text
    links = sorted(set(re.findall(rf"/admin/vendors/{vid}/checks/\d+/files/\d+", hist)))
    if not links:
        raise ScenarioError("no evidence links on the history page")
    for link in links:
        r = bailey.get(link)
        if "attachment" not in r.headers.get("content-disposition", "") or not r.content:
            raise ScenarioError(f"evidence {link}: {r.headers.get('content-disposition')}")
    bailey.get(re.sub(r"/files/\d+$", "/files/99", links[0]), expect=404)
    return links


def settings_and_access(bailey: Session, riley: Session, link: str) -> dict:
    settings = r"/admin/vendors/sam-settings"
    bailey.submit("/admin/vendors", settings, "SAM settings out of range (refuse)", ok=False, warn_days="9999")
    valid = {"warn_days": "30", "recheck_days": "25", "daily_limit": "300"}
    bailey.submit("/admin/vendors", settings, "SAM settings valid", **valid)
    out = {
        "requestor_register": riley.c.get("/admin/vendors").status_code,
        "requestor_evidence": riley.c.get(link).status_code,
    }
    if out["requestor_register"] != 403 or out["requestor_evidence"] != 403:
        raise ScenarioError(f"requestor access {out}")
    return out


def ready_to_order(bailey: Session, riley: Session, vid: int) -> int:
    """A $900 Direct request, approved and accepted, with the flagged vendor chosen and the order details set."""
    rid = new_request(riley, "INTEG-3 order from a flagged vendor")
    approve_as(("projlead@example.com", "proglead@example.com", "finance@example.com"), rid)
    page, edit = f"/requests/{rid}", f"/admin/requests/{rid}/edit"
    bailey.submit(page, rf"/admin/requests/{rid}/accept", "accept")
    bailey.submit(page, rf"/admin/requests/{rid}/vendor", "choose the flagged vendor", vendor_id=vid)
    for cat in ("SAM entity report", "SAM exclusions report", "Size and socio form"):
        attach(bailey, rid, cat)
    details = {"payment_method": "pcard", "order_method": "online", "final_order_amount": "900"}
    bailey.submit(edit, rf"{edit}$", "order details", flowdowns_confirmed="on", reason="integration test", **details)
    return rid


def order_gate(bailey: Session, rid: int) -> str:
    """Ordering is refused for the SAM.gov results; the override needs a reason; with one it orders."""
    page, status = f"/requests/{rid}", rf"/admin/requests/{rid}/status"
    _, fl, _ = bailey.submit(
        page, status, "order without override (refuse)", ok=False, new_status="ordered", reason="x"
    )
    message = next(m for k, m in fl if k == "error")[:160]
    if "SAM.gov" not in message:
        raise ScenarioError(f"gate refused for another reason: {fl}")
    step = "order with override and no reason (refuse)"
    bailey.submit(page, status, step, ok=False, new_status="ordered", reason="", override="on")
    why = "Contracts lead approved for the pilot test"
    bailey.submit(page, status, "order with override and reason", new_status="ordered", reason=why, override="on")
    html = bailey.get(page).text
    if status_of(html) != "ordered" or "despite" not in html:
        raise ScenarioError(f"override: status {status_of(html)}")
    return message


def export_sheets(frankie: Session) -> tuple[list[str], int]:
    x = frankie.get("/admin/export/procurement-logs.xlsx")
    wb = load_workbook(io.BytesIO(x.content), read_only=True)
    if "Vendor register" not in wb.sheetnames:
        raise ScenarioError(f"sheets {wb.sheetnames}")
    return wb.sheetnames, len(list(wb["Vendor register"].iter_rows(values_only=True))) - 1


def main() -> dict:
    bailey, riley, frankie = (sign_in(e) for e in ("buyer@example.com", "requestor@example.com", "finance@example.com"))
    have = check_vendors(bailey)
    vid = have["Summit Electronics Supply"][0]
    links = evidence_links(bailey, vid)
    out = {"results": {n: have[n][1] for n in VENDORS}, "evidence_files": len(links)}
    out |= settings_and_access(bailey, riley, links[0])
    rid = ready_to_order(bailey, riley, vid)
    out["gate_message"], out["override_order"] = order_gate(bailey, rid), rid
    out["export_sheets"], out["register_rows"] = export_sheets(frankie)
    return out


if __name__ == "__main__":
    try:
        print("PASS", json.dumps(main()))
    except ScenarioError as e:
        print("FAIL", e)
        sys.exit(1)
