"""Admin reference data, routing rules, settings, groups, categories, system status and email log."""

from __future__ import annotations

from fastapi import Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import workflow as wf
from app.auth import admin_user
from app.authority import (
    check_group_assignment,
    check_group_members,
    check_group_reactivation,
    check_lead,
    check_routing_rules,
)
from app.config import get_settings
from app.db import get_db
from app.models import (
    MAX_APPROVERS,
    Account,
    ApprovalGroup,
    ApprovalStep,
    CostType,
    Location,
    OutboxMessage,
    Project,
    PurchaseCategory,
    PurchaseRequest,
    RequestStatus,
    RouteKind,
    RouteRule,
    StepState,
    User,
)
from app.web.admin.shared import (
    admin_context,
    csrf,
    parse_assignee,
    router,
)
from app.web.common import (
    flash,
    opt_int,
    parse_money,
    redirect,
    render,
)

# --------------------------------------------------------------------------- reference data


@router.get("/reference")
def reference(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    return render(
        request,
        "admin/reference.html",
        user=user,
        projects=db.scalars(select(Project).order_by(Project.is_active.desc(), Project.name)).all(),
        accounts=db.scalars(select(Account).order_by(Account.cost_type, Account.is_active.desc(), Account.name)).all(),
        locations=db.scalars(select(Location).order_by(Location.name)).all(),
        **admin_context(db),
    )


@router.post("/projects", dependencies=csrf)
async def save_project(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    f = await request.form()
    pid = opt_int(f.get("id"))
    p = db.get(Project, pid) if pid else Project()
    try:
        for field in ("project_lead_id", "program_lead_id"):
            new_id = opt_int(f.get(field))
            check_lead(db, user, getattr(p, field), db.get(User, new_id) if new_id else None)
    except wf.WorkflowError as e:
        flash(request, str(e), "error")
        return redirect("/admin/reference#projects")
    p.name = str(f.get("name", "")).strip()
    p.program_name = str(f.get("program_name", "")).strip()
    p.number = str(f.get("number", "")).strip()
    p.project_lead_id = opt_int(f.get("project_lead_id"))
    p.program_lead_id = opt_int(f.get("program_lead_id"))
    p.prime_contract = str(f.get("prime_contract", "")).strip()[:200]
    p.dpas_rating = str(f.get("dpas_rating", "")).strip()[:20]
    p.flowdown_clauses = str(f.get("flowdown_clauses", "")).strip()
    p.is_active = f.get("is_active") == "on" if pid else True
    if not p.name or not p.number:
        flash(request, "Project name and number are required.", "error")
        return redirect("/admin/reference#projects")
    if not pid:
        db.add(p)
    db.flush()
    wf.audit(
        db,
        None,
        user,
        "project_saved",
        f"Project {p.label} saved",
        project_lead_id=p.project_lead_id,
        program_lead_id=p.program_lead_id,
        active=p.is_active,
    )
    db.commit()
    flash(request, f"Saved project {p.label}. New requests route to its current leads.", "success")
    return redirect("/admin/reference#projects")


@router.post("/accounts", dependencies=csrf)
async def save_account(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    f = await request.form()
    aid = opt_int(f.get("id"))
    a = db.get(Account, aid) if aid else Account()
    try:
        a.cost_type = CostType(str(f.get("cost_type", "")))
    except ValueError:
        flash(request, "Choose Direct or Indirect.", "error")
        return redirect("/admin/reference#accounts")
    a.name = str(f.get("name", "")).strip()
    a.number = str(f.get("number", "")).strip()
    a.requires_asset_tag = f.get("requires_asset_tag") == "on"
    a.is_active = f.get("is_active") == "on" if aid else True
    if not a.name or not a.number:
        flash(request, "Account name and number are required.", "error")
        return redirect("/admin/reference#accounts")
    if not aid:
        db.add(a)
    db.flush()
    wf.audit(db, None, user, "account_saved", f"Account {a.label} saved", active=a.is_active)
    db.commit()
    flash(request, f"Saved account {a.label}.", "success")
    return redirect("/admin/reference#accounts")


@router.post("/locations", dependencies=csrf)
async def save_location(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    f = await request.form()
    lid = opt_int(f.get("id"))
    loc = db.get(Location, lid) if lid else Location()
    loc.name = str(f.get("name", "")).strip()
    loc.address = str(f.get("address", "")).strip()
    loc.is_remote = f.get("is_remote") == "on"
    loc.is_active = f.get("is_active") == "on" if lid else True
    if not loc.name:
        flash(request, "Location name is required.", "error")
        return redirect("/admin/reference#locations")
    if not lid:
        db.add(loc)
    db.flush()
    wf.audit(db, None, user, "location_saved", f"Location {loc.name} saved")
    db.commit()
    flash(request, f"Saved location {loc.name}.", "success")
    return redirect("/admin/reference#locations")


# --------------------------------------------------------------------------- routing rules + groups


@router.get("/routing")
def routing(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    rules = db.scalars(select(RouteRule).order_by(RouteRule.cost_type, RouteRule.sequence)).all()
    groups = db.scalars(select(ApprovalGroup).order_by(ApprovalGroup.name)).all()
    categories = db.scalars(
        select(PurchaseCategory).order_by(PurchaseCategory.is_active.desc(), PurchaseCategory.name)
    ).all()
    return render(
        request,
        "admin/routing.html",
        user=user,
        rules=rules,
        groups=groups,
        categories=categories,
        settings=wf.get_app_settings(db),
        kinds=list(RouteKind),
        problems=wf.validate_rules(db),
        po_warning=wf.po_review_warning(db),
        **admin_context(db),
    )


@router.post("/routing/rules", dependencies=csrf)
async def save_rules(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    """Replace the rule list for one cost type with the submitted rows (in order)."""
    f = await request.form()
    try:
        ct = CostType(str(f.get("cost_type", "")))
    except ValueError:
        raise HTTPException(status_code=400) from None
    kinds, labels, targets = f.getlist("kind"), f.getlist("label"), f.getlist("target")
    new_rules: list[RouteRule] = []
    for kind, label, target in zip(kinds, labels, targets, strict=False):
        if not kind:
            continue
        k = RouteKind(str(kind))
        r = RouteRule(
            cost_type=ct,
            sequence=len(new_rules) + 1,
            kind=k,
            label=str(label).strip() or k.value.replace("_", " ").title(),
        )
        if k in (RouteKind.GROUP, RouteKind.USER):
            u, g = parse_assignee(db, str(target))
            if (k == RouteKind.GROUP and g is None) or (k == RouteKind.USER and u is None):
                flash(request, f"Rule '{r.label}': choose a {'group' if k == RouteKind.GROUP else 'person'}.", "error")
                return redirect("/admin/routing")
            r.group, r.user = g, u
        if ct == CostType.INDIRECT and k in (RouteKind.PROJECT_LEAD, RouteKind.PROGRAM_LEAD):
            flash(
                request, "Indirect requests have no project, so they can't route to project or program leads.", "error"
            )
            return redirect("/admin/routing")
        new_rules.append(r)
    s = wf.get_app_settings(db)
    extra = 1 if (s.threshold_amount is not None and s.threshold_group_id) else 0
    if not new_rules or len(new_rules) + extra > MAX_APPROVERS:
        flash(
            request,
            f"Each cost type needs 1–{MAX_APPROVERS - extra} rules (the threshold step uses one of the {MAX_APPROVERS} slots).",
            "error",
        )
        return redirect("/admin/routing")
    old_rules = db.scalars(select(RouteRule).where(RouteRule.cost_type == ct)).all()
    try:
        check_routing_rules(db, user, old_rules, new_rules)
    except wf.WorkflowError as e:
        flash(request, str(e), "error")
        return redirect("/admin/routing")
    for old in old_rules:
        db.delete(old)
    db.flush()
    db.add_all(new_rules)
    wf.audit(
        db,
        None,
        user,
        "routing_changed",
        f"{ct.value.title()} routing set",
        rules=[f"{r.sequence}. {r.label} ({r.kind.value})" for r in new_rules],
    )
    db.commit()
    flash(request, "Routing saved. It applies to requests submitted from now on.", "success")
    return redirect("/admin/routing")


@router.post("/routing/threshold", dependencies=csrf)
async def save_threshold(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    f = await request.form()
    errors: list[str] = []
    amount = parse_money(f.get("threshold_amount"), "Threshold", errors)
    gid = opt_int(f.get("threshold_group_id"))
    fy = opt_int(f.get("fiscal_year_start_month")) or 7
    tolerance = parse_money(f.get("overrun_tolerance_pct"), "Cost-increase tolerance", errors)
    price_threshold = parse_money(f.get("price_analysis_threshold"), "Price-analysis threshold", errors)
    sam_age = opt_int(f.get("sam_check_max_age_days"))
    if not errors and (tolerance is None or not sam_age):
        errors.append("Tolerance and SAM check age are required.")
    if not errors and not (tolerance <= 500 and 1 <= sam_age <= 3650):
        errors.append("The cost-increase tolerance can be at most 500%, and the SAM check age 1–3,650 days.")
    if errors or not 1 <= fy <= 12:
        flash(request, " ".join(errors) or "Fiscal year start month must be 1–12.", "error")
        return redirect("/admin/routing")
    s = wf.get_app_settings(db)
    old = (s.threshold_amount, s.threshold_group_id)
    if amount is not None and not _group_assignment_allowed(request, db, user, old[1], gid):
        return redirect("/admin/routing")
    s.threshold_amount, s.threshold_group_id = amount, gid
    s.threshold_label = str(f.get("threshold_label", "")).strip() or "Executive (over threshold)"
    s.fiscal_year_start_month = fy
    s.overrun_tolerance_pct = tolerance
    s.price_analysis_threshold = price_threshold
    s.sam_check_max_age_days = sam_age
    db.flush()
    problems = wf.validate_rules(db)
    if any("limit" in p for p in problems):
        db.rollback()
        flash(request, " ".join(problems), "error")
        return redirect("/admin/routing")
    wf.audit(
        db,
        None,
        user,
        "threshold_changed",
        f"Threshold set to {amount} → group {gid}",
        before=[str(old[0]), old[1]],
        fiscal_year_start_month=fy,
        overrun_tolerance_pct=tolerance,
        price_analysis_threshold=price_threshold,
        sam_check_max_age_days=sam_age,
    )
    db.commit()
    flash(request, "Settings saved.", "success")
    return redirect("/admin/routing")


@router.post("/routing/procedure", dependencies=csrf)
async def save_procedure(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    f = await request.form()
    errors: list[str] = []
    direct = parse_money(f.get("rfq_direct_threshold"), "RFQ threshold (Direct)", errors)
    indirect = parse_money(f.get("rfq_indirect_threshold"), "RFQ threshold (Indirect)", errors)
    po = parse_money(f.get("po_threshold"), "PO threshold", errors)
    box = str(f.get("procurement_mailbox", "")).strip()
    if box and ("@" not in box or " " in box or len(box) > 255):
        errors.append("The shared mailbox must be a single email address, like pr@yourdomain.")
    gid = opt_int(f.get("po_review_group_id"))
    if gid is not None and db.get(ApprovalGroup, gid) is None:
        errors.append("Choose an existing group for PO review.")
    if errors:
        flash(request, " ".join(errors), "error")
        return redirect("/admin/routing#procedure")
    s = wf.get_app_settings(db)
    if not _group_assignment_allowed(request, db, user, s.po_review_group_id, gid):
        return redirect("/admin/routing#procedure")
    keys = (
        "procurement_mailbox",
        "rfq_direct_threshold",
        "rfq_indirect_threshold",
        "po_threshold",
        "po_review_group_id",
    )
    before = {k: str(getattr(s, k)) for k in keys}
    s.procurement_mailbox, s.rfq_direct_threshold, s.rfq_indirect_threshold = box, direct, indirect
    s.po_threshold, s.po_review_group_id = po, gid
    wf.audit(
        db,
        None,
        user,
        "procedure_changed",
        "Procurement procedure settings changed",
        before=before,
        after={k: str(getattr(s, k)) for k in keys},
    )
    db.commit()
    flash(request, "Procedure settings saved.", "success")
    return redirect("/admin/routing#procedure")


@router.post("/routing/notifications", dependencies=csrf)
async def save_notifications(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    f = await request.form()
    vals = {
        k: opt_int(f.get(k))
        for k in ("reminder_after_days", "reminder_repeat_days", "reminder_max", "escalate_after_days")
    }
    limits = {
        "reminder_after_days": (0, 60),
        "reminder_repeat_days": (1, 30),
        "reminder_max": (0, 50),
        "escalate_after_days": (0, 60),
    }
    bad = [k for k, v in vals.items() if v is None or not limits[k][0] <= v <= limits[k][1]]
    if bad:
        flash(
            request,
            "Enter whole numbers: first reminder 0–60 days, repeat every 1–30 days, at most 0–50 "
            "reminders, escalate after 0–60 days.",
            "error",
        )
        return redirect("/admin/routing#notifications")
    s = wf.get_app_settings(db)
    before = {k: getattr(s, k) for k in (*vals, "notify_on_submit", "notify_on_step")}
    for k, v in vals.items():
        setattr(s, k, v)
    s.notify_on_submit = f.get("notify_on_submit") is not None
    s.notify_on_step = f.get("notify_on_step") is not None
    after = {k: getattr(s, k) for k in before}
    wf.audit(db, None, user, "notifications_changed", "Email notification settings changed", before=before, after=after)
    db.commit()
    flash(request, "Notification settings saved.", "success")
    return redirect("/admin/routing#notifications")


@router.get("/status")
def system_status(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    """The deep health checks with their details, plus the numbers an on-call person asks for first."""
    from app.health import overall_ok, run_checks

    checks = run_checks(db)
    counts = dict(db.execute(select(PurchaseRequest.status, func.count()).group_by(PurchaseRequest.status)).all())
    stuck = db.scalars(
        select(ApprovalStep)
        .join(PurchaseRequest)
        .where(
            PurchaseRequest.status == RequestStatus.IN_APPROVAL,
            ApprovalStep.round == PurchaseRequest.approval_round,
            ApprovalStep.state.in_([StepState.PENDING, StepState.UNASSIGNED]),
            ApprovalStep.escalated_at.is_not(None),
        )
    ).all()
    return render(
        request,
        "admin/status.html",
        user=user,
        checks=checks,
        ok=overall_ok(checks),
        counts=counts,
        escalated=stuck,
        env=get_settings().env,
        mail_backend=get_settings().mail_backend,
    )


@router.get("/email")
def email_log(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    """The most recent emails the app queued, so admins can confirm who was told what."""
    msgs = db.scalars(select(OutboxMessage).order_by(OutboxMessage.id.desc()).limit(200)).all()
    return render(request, "admin/email.html", user=user, msgs=msgs, mail_backend=get_settings().mail_backend)


def _group_assignment_allowed(
    request: Request, db: Session, user: User, old_id: int | None, new_id: int | None
) -> bool:
    """False (with a flashed reason) when `user` would route an approval step to a group they belong to."""
    try:
        check_group_assignment(user, old_id, db.get(ApprovalGroup, new_id) if new_id else None)
    except wf.WorkflowError as e:
        flash(request, str(e), "error")
        return False
    return True


@router.post("/groups", dependencies=csrf)
async def save_group(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    f = await request.form()
    gid = opt_int(f.get("id"))
    g = db.get(ApprovalGroup, gid) if gid else ApprovalGroup()
    name = str(f.get("name", "")).strip()
    if not name:
        flash(request, "Group name is required.", "error")
        return redirect("/admin/routing#groups")
    member_ids = {n for n in (opt_int(x) for x in f.getlist("member_ids")) if n}
    members = list(db.scalars(select(User).where(User.id.in_(member_ids))).all()) if member_ids else []
    try:
        check_group_members(db, user, g.members, members)
        check_group_reactivation(user, g, f.get("is_active") == "on" if gid else True)
    except wf.WorkflowError as e:
        flash(request, str(e), "error")
        return redirect("/admin/routing#groups")
    g.name, g.members = name, members
    g.is_active = f.get("is_active") == "on" if gid else True
    if not gid:
        db.add(g)
    db.flush()
    wf.audit(db, None, user, "group_saved", f"Group {g.name} saved", members=[m.email for m in g.members])
    db.commit()
    flash(request, f"Saved group {g.name}.", "success")
    return redirect("/admin/routing#groups")


# --------------------------------------------------------------------------- categories


@router.post("/categories", dependencies=csrf)
async def save_category(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    f = await request.form()
    cid = opt_int(f.get("id"))
    c = db.get(PurchaseCategory, cid) if cid else PurchaseCategory()
    c.name = str(f.get("name", "")).strip()[:100]
    if not c.name:
        flash(request, "Category name is required.", "error")
        return redirect("/admin/routing#categories")
    gid = opt_int(f.get("review_group_id"))
    if not _group_assignment_allowed(request, db, user, c.review_group_id, gid):
        return redirect("/admin/routing#categories")
    c.review_group_id = gid
    c.review_label = str(f.get("review_label", "")).strip()[:100] or ("Review" if gid else "")
    c.is_active = f.get("is_active") == "on" if cid else True
    if not cid:
        db.add(c)
    db.flush()
    wf.audit(db, None, user, "category_saved", f"Category {c.name} saved", review_group_id=gid, active=c.is_active)
    db.commit()
    flash(request, f"Saved category {c.name}.", "success")
    return redirect("/admin/routing#categories")
