"""Scenario 2: separation of duties through the web pages.

- A requestor who is also an approver on their own request: that step waits UNASSIGNED for an admin.
- An admin can't grant themselves authority (group, limit, delegation, project lead) or act on their own request.
- An admin who set someone's password can't then give that account an admin role.
- A requestor gets 403 on admin pages; an uninvolved person gets 404 on someone else's request."""

import json
import re
import sys

from drv import EVID, Form, ScenarioError, Session, approve_as, forms, log, sign_in, status_of, today


def form_with(sess: Session, page: str, action: str, **fields: object) -> Form:
    for f in forms(sess.get(page).text):
        d = f.data()
        if f.action == action and all(d.get(k) == [str(v)] for k, v in fields.items()):
            return f
    raise ScenarioError(f"no {action} form with {fields} on {page}")


def new_request(sess: Session, title: str) -> int:
    f = sess.form("/requests/new", r"^/requests/new$")
    data = f.data(
        title=title,
        cost_type="direct",
        project_id=f.options("project_id")[0][0],
        direct_account_id=next(v for v, t in f.options("direct_account_id") if "OTHER" not in t),
        location_id=f.options("location_id")[0][0],
        category_id=f.option("category_id", "Equipment (non-IT)"),
        competition_type="competed",
        quotes_received="3",
        need_by_date=today(30),
        line_description=["Bench power supply"],
        line_part_number=["PS-1"],
        line_vendor=["Cedar Ridge Machining"],
        line_quantity=["1"],
        line_unit_price=["900.00"],
        line_url=[""],
        line_notes=[""],
        line_unit_of_measure=["EA"],
        shipping="",
        sales_tax="",
        action="submit",
    )
    r = sess.c.post("/requests/new", data=data)
    if r.status_code != 303:
        raise ScenarioError(f"{sess.who}: create request HTTP {r.status_code}")
    rid = int(re.search(r"/requests/(\d+)", r.headers["location"]).group(1))
    sub = sess.form(f"/requests/{rid}/submit", rf"/requests/{rid}/submit$")
    picks = {n: sub.options(n)[0][0] for n in sub.raw["selects"] if n.startswith("step_")}
    sess.submit(f"/requests/{rid}/submit", rf"/requests/{rid}/submit$", "submit for approval", action="submit", **picks)
    return rid


def own_step_waits(pat: Session) -> list[str]:
    """The project lead requests on their own project: their step waits unassigned, with no Approve button."""
    rid = new_request(pat, "INTEG-2a project lead's own request")
    html = pat.get(f"/requests/{rid}").text
    states = re.findall(r'<li class="step st-(\w+)">', html)
    if "skipped" in states or "approved" in states[:1] or "unassigned" not in states:
        raise ScenarioError(f"own-step states {states}")
    if any(re.search(rf"/requests/{rid}/steps/\d+/decide", f.action) for f in forms(html)):
        raise ScenarioError("the requestor was offered an Approve button on their own request")
    return states


def no_self_limit(bailey: Session, me: int) -> None:
    """Lowering one's own limit is allowed; raising it, or removing it, is refused."""
    for limit, refuse in (("999999", False), ("9999999", True), ("", True)):
        u = form_with(bailey, "/admin/users", "/admin/users", id=me)
        step = f"buyer sets own limit to {limit or 'no limit'}" + (" (refuse)" if refuse else "")
        _, fl, _ = bailey.post("/admin/users", u.data(approval_limit=limit), step=step)
        if refuse != any(k == "error" for k, _ in fl):
            raise ScenarioError(f"own limit {limit or 'no limit'}: {fl}")


def finance_group(bailey: Session) -> Form:
    return next(
        f
        for f in forms(bailey.get("/admin/routing").text)
        if f.action == "/admin/groups" and f.data().get("name") == ["Finance"]
    )


def no_self_group_delegation_or_lead(bailey: Session, me: int, finance_id: int) -> None:
    members = [v for v, _, sel in finance_group(bailey).raw["selects"]["member_ids"] if sel]
    joined = finance_group(bailey).data(member_ids=[*members, str(me)])
    bailey.post("/admin/groups", joined, step="buyer joins Finance group (refuse)")
    if str(me) in [v for v, _, sel in finance_group(bailey).raw["selects"]["member_ids"] if sel]:
        raise ScenarioError("buyer added themselves to Finance")
    delegate = {"delegate_id": me, "until": today(5)}
    step = "delegate Finance's approvals to self (refuse)"
    bailey.submit("/admin/users", rf"/admin/users/{finance_id}/delegation", step, ok=False, **delegate)
    projects = forms(bailey.get("/admin/reference").text)
    p = next(f for f in projects if f.action == "/admin/projects" and f.data().get("id", [""])[0])
    bailey.post("/admin/projects", p.data(project_lead_id=me), step="buyer names self project lead (refuse)")
    projects = forms(bailey.get("/admin/reference").text)
    p2 = next(f for f in projects if f.action == "/admin/projects" and f.data().get("id") == p.data()["id"])
    if p2.data().get("project_lead_id") == [str(me)]:
        raise ScenarioError("buyer made themselves project lead")


def no_acting_on_own_request(bailey: Session) -> tuple[int, str]:
    """Others approve the buyer's own request; the buyer is refused accepting it for Procurement."""
    own = new_request(bailey, "INTEG-2c buyer's own request")
    page = f"/requests/{own}"
    approve_as(("projlead@example.com", "proglead@example.com", "finance@example.com"), own)
    if status_of(bailey.get(page).text) != "approved":
        raise ScenarioError(f"the buyer's own request did not reach approved: {status_of(bailey.get(page).text)}")
    accept = f"/admin/requests/{own}/accept"  # a plain path, also used as the form pattern
    if bailey.has_form(page, accept):
        bailey.submit(page, accept, "buyer accepts own request (refuse)", ok=False)
    else:  # not offered: try it directly
        token = next(f.data()["csrf_token"][0] for f in forms(bailey.get(page).text) if "csrf_token" in f.data())
        code, fl, _ = bailey.post(accept, {"csrf_token": token}, step="buyer accepts own request by POST (refuse)")
        if code < 400 and not any(k == "error" for k, _ in fl):
            raise ScenarioError(f"direct POST accepted the buyer's own request: HTTP {code} {fl}")
    if (st := status_of(bailey.get(page).text)) != "approved":
        raise ScenarioError(f"the buyer's own request moved to {st}")
    return own, st


def password_setter_cannot_grant_admin(admin: Session, riley_id: int) -> None:
    f = form_with(admin, "/admin/users", "/admin/users", id=riley_id)
    admin.post("/admin/users", f.data(role_procurement_admin="on"), step="password-setter grants admin role (refuse)")
    roles = form_with(admin, "/admin/users", "/admin/users", id=riley_id).data()
    if "on" in (roles.get("role_procurement_admin") or []):
        raise ScenarioError("the admin who set Riley's password granted Riley an admin role")


def main() -> dict:
    ids = json.loads((EVID / "ids.json").read_text())
    pat, riley, bailey, hr = (
        sign_in(e) for e in ("projlead@example.com", "requestor@example.com", "buyer@example.com", "hr@example.com")
    )
    out = {"own_step_states": own_step_waits(pat)}
    me = ids["buyer@example.com"]
    no_self_limit(bailey, me)
    no_self_group_delegation_or_lead(bailey, me, ids["finance@example.com"])
    own, out["own_request_status"] = no_acting_on_own_request(bailey)
    password_setter_cannot_grant_admin(sign_in("integ-admin@example.com"), ids["requestor@example.com"])
    out["requestor_admin_page"] = riley.c.get("/admin").status_code
    out["uninvolved_other_request"] = hr.c.get(f"/requests/{own}").status_code
    if out["requestor_admin_page"] != 403 or out["uninvolved_other_request"] != 404:
        raise ScenarioError(f"access: {out}")
    log(who="scenario2", step="summary", http=200, flash=[], **out)
    return out


if __name__ == "__main__":
    try:
        print("PASS", json.dumps(main()))
    except ScenarioError as e:
        print("FAIL", e)
        sys.exit(1)
