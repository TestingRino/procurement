"""Requestor and approver pages: my requests, create/edit, detail, decide, files, notes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import or_, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app import workflow as wf
from app.auth import current_user
from app.db import get_db
from app.models import (
    ATTACHMENT_CATEGORIES,
    PHOTO_CATEGORY,
    ApprovalStep,
    Attachment,
    CostType,
    Note,
    PurchaseRequest,
    RequestStatus,
    User,
    may_upload_category,
)
from app.security import verify_csrf
from app.storage import UploadRejectedError, image_type, path_for, save_upload
from app.web.common import (
    apply_request_form,
    apply_requested_for,
    flash,
    opt_int,
    parse_date,
    parse_qty,
    redirect,
    reference_choices,
    render,
)

router = APIRouter()
csrf = [Depends(verify_csrf)]


def lock_request(db: Session, req_id: int) -> PurchaseRequest | None:
    """Load a request and hold its row until this transaction ends (SELECT ... FOR UPDATE).

    Every handler that changes a request starts with this, so two people acting at once (two
    approvers, a double click) are handled one after the other, each seeing the other's result,
    instead of both acting on the same stale state. SQLite (development) ignores the lock."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SET LOCAL lock_timeout = '15s'"))
    try:
        return db.scalar(
            select(PurchaseRequest)
            .where(PurchaseRequest.id == req_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    except OperationalError as e:
        db.rollback()
        raise HTTPException(
            status_code=409, detail="Someone else is changing this request right now. Wait a few seconds and try again."
        ) from e


def load_request(db: Session, req_id: int, user: User, lock: bool = False) -> PurchaseRequest:
    req = lock_request(db, req_id) if lock else db.get(PurchaseRequest, req_id)
    if req is None or not wf.can_view(req, user):
        # Same answer for "missing" and "not yours" so IDs cannot be probed.
        raise HTTPException(status_code=404, detail="Request not found.")
    return req


@router.get("/")
def home(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    mine = db.scalars(
        select(PurchaseRequest)
        .where(or_(PurchaseRequest.requestor_id == user.id, PurchaseRequest.submitted_by_id == user.id))
        .order_by(PurchaseRequest.updated_at.desc())
    ).all()
    pending = wf.pending_for(db, user)
    return render(request, "requests/home.html", user=user, mine=mine, pending=pending)


@router.get("/approvals")
def approvals(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    pending = wf.pending_for(db, user)
    decided = db.scalars(
        select(ApprovalStep)
        .where(ApprovalStep.decided_by_id == user.id)
        .order_by(ApprovalStep.decided_at.desc())
        .limit(50)
    ).all()
    return render(request, "approvals/inbox.html", user=user, pending=pending, decided=decided)


@router.get("/requests/new")
def new_form(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    req = PurchaseRequest(title="", cost_type=CostType.INDIRECT, requestor=user, lines=[])
    return render(request, "requests/form.html", user=user, req=req, errors=[], **reference_choices(db))


@router.post("/requests/new", dependencies=csrf)
async def create(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    form = await request.form()
    req = PurchaseRequest(requestor_id=user.id, title="", cost_type=CostType.INDIRECT, status=RequestStatus.DRAFT)
    db.add(req)
    req.requestor = user
    errors = apply_requested_for(db, req, form, user) + apply_request_form(db, req, form)
    if errors:
        # Render first (it reads the in-memory values the user typed), then discard.
        resp = render(request, "requests/form.html", 422, user=user, req=req, errors=errors, **reference_choices(db))
        db.rollback()
        return resp
    db.flush()
    wf.audit(db, req, user, "created", "Draft created")
    return await _save_then_maybe_submit(request, db, req, user, form.get("action") == "submit")


async def _save_then_maybe_submit(request, db, req, user, submit):  # type: ignore[no-untyped-def]
    if submit:
        db.commit()  # keep the draft whatever happens next
        problems = wf.validate_for_submit(db, req)
        if problems:
            flash(request, "Saved as draft, not submitted: " + " ".join(problems), "error")
            return redirect(f"/requests/{req.id}/edit")
        # HR step 2: the requestor chooses who approves before it goes out.
        return redirect(f"/requests/{req.id}/submit")
    else:
        db.commit()
        flash(request, "Draft saved. Submit it when it's ready.", "success")
    return redirect(f"/requests/{req.id}")


@router.get("/requests/{req_id}/edit")
def edit_form(req_id: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    req = load_request(db, req_id, user)
    if not wf.can_requestor_edit(req, user):
        flash(request, "This request can't be edited now. Ask Procurement if something must change.", "error")
        return redirect(f"/requests/{req.id}")
    return render(request, "requests/form.html", user=user, req=req, errors=[], **reference_choices(db))


@router.post("/requests/{req_id}/edit", dependencies=csrf)
async def edit(req_id: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    req = load_request(db, req_id, user, lock=True)
    if not wf.can_requestor_edit(req, user):
        raise HTTPException(status_code=409, detail="This request can no longer be edited by the requestor.")
    form = await request.form()
    errors = apply_requested_for(db, req, form, user) if req.status == RequestStatus.DRAFT else []
    errors += apply_request_form(db, req, form)
    if errors:
        resp = render(request, "requests/form.html", 422, user=user, req=req, errors=errors, **reference_choices(db))
        db.rollback()
        return resp
    wf.audit(db, req, user, "edited", "Edited by requestor", total=req.total)
    return await _save_then_maybe_submit(request, db, req, user, form.get("action") == "submit")


@router.post("/requests/import-form", dependencies=csrf)
def import_form(  # type: ignore[no-untyped-def]
    request: Request,
    file: UploadFile | None = File(None),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """Create a draft from a filled-in Excel PR Request Form (the old template).

    A plain `def` so FastAPI runs the blocking workbook parse in its thread pool, not on the event loop."""
    from app import history_import
    from app.config import get_settings
    from app.importer import ImportFileError

    if file is None or not file.filename:
        flash(request, "Choose the filled-in Excel PR form.", "error")
        return redirect("/requests/new")
    data = file.file.read(get_settings().upload_max_bytes + 1)  # one byte over the cap is refused when parsed
    try:
        req, notes = history_import.draft_from_pr_form(db, data, file.filename, user)
    except ImportFileError as e:
        db.rollback()
        flash(request, str(e), "error")
        return redirect("/requests/new")
    db.commit()
    flash(request, f"Draft created from {file.filename}. " + " ".join(notes), "success")
    return redirect(f"/requests/{req.id}/edit")


@router.get("/requests/line-row")
def line_row(request: Request, user: User = Depends(current_user)):  # type: ignore[no-untyped-def]
    """HTMX partial: one empty line-item row."""
    return render(request, "requests/_line_row.html", li=None)


@router.get("/requests/{req_id}")
def detail(req_id: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    req = load_request(db, req_id, user)
    decidable = {s.id: wf.can_decide(req, s, user)[0] for s in req.current_steps}
    from app import purchasing
    from app.web.admin import admin_context, purchasing_context

    ctx = {**admin_context(db), **purchasing_context(db)} if user.is_admin else {}
    return render(
        request,
        "requests/detail.html",
        user=user,
        req=req,
        decidable=decidable,
        can_edit=wf.can_requestor_edit(req, user),
        categories=[c for c in ATTACHMENT_CATEGORIES if may_upload_category(user, req, c)],
        files=[a for a in req.attachments if a.removed_at is None],
        photo_category=PHOTO_CATEGORY,
        removed_files=[a for a in req.attachments if a.removed_at is not None],
        checklist=purchasing.checklist(db, req),
        assets_needed=purchasing.assets_required(req),
        can_receive=req.requestor_id == user.id or user.is_admin,
        tolerance=wf.tolerance_limit(db, req),
        today=wf.today(),
        proc=purchasing.procurement_view(db, req, user),
        **ctx,
    )


@router.get("/requests/{req_id}/submit")
def choose_approvers(req_id: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    """Show the approval steps this request will get; the requestor picks the person for each
    group step (routing decides which roles must approve)."""
    req = load_request(db, req_id, user)
    if req.status not in (RequestStatus.DRAFT, RequestStatus.RETURNED) or not (req.is_party(user) or user.is_admin):
        return redirect(f"/requests/{req.id}")
    problems = wf.validate_for_submit(db, req)
    try:
        preview = wf.chain_preview(db, req) if not problems else []
    except wf.WorkflowError as e:
        problems, preview = [str(e)], []
    return render(
        request, "requests/submit.html", user=user, req=req, problems=problems, preview=list(enumerate(preview))
    )


@router.post("/requests/{req_id}/submit", dependencies=csrf)
async def submit(req_id: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    req = load_request(db, req_id, user, lock=True)
    form = await request.form()
    choices: dict[int, int] = {}
    for key, val in form.items():
        step_no, chosen = opt_int(key[5:]) if key.startswith("step_") else None, opt_int(val)
        if step_no is not None and chosen:
            choices[step_no] = chosen
    try:
        preview = wf.chain_preview(db, req)
        if any(len(opts) > 1 and i not in choices for i, (_s, opts) in enumerate(preview)):
            raise wf.WorkflowError("Choose an approver for every step that asks for one.")
        wf.submit(db, req, user, choices)
        db.commit()
        flash(request, f"Submitted {req.ref} for approval. You'll get an email as each step is decided.", "success")
    except wf.WorkflowError as e:
        db.rollback()
        flash(request, f"Not submitted: {e}", "error")
        return redirect(f"/requests/{req_id}/submit")
    return redirect(f"/requests/{req_id}")


@router.post("/requests/{req_id}/withdraw", dependencies=csrf)
def withdraw(
    req_id: int,
    request: Request,
    reason: str = Form(""),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):  # type: ignore[no-untyped-def]
    req = load_request(db, req_id, user, lock=True)
    try:
        wf.cancel_by_requestor(db, req, user, reason)
        db.commit()
        flash(request, "Request withdrawn.", "success")
    except wf.WorkflowError as e:
        db.rollback()
        flash(request, str(e), "error")
    return redirect(f"/requests/{req_id}")


@router.post("/requests/{req_id}/steps/{step_id}/decide", dependencies=csrf)
def decide(  # type: ignore[no-untyped-def]
    req_id: int,
    step_id: int,
    request: Request,
    decision: str = Form(...),
    comment: str = Form(""),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    req = load_request(db, req_id, user, lock=True)
    step = db.get(ApprovalStep, step_id)
    if step is None or step.request_id != req.id:
        raise HTTPException(status_code=404)
    try:
        wf.decide(db, req, step, user, decision, comment)
        db.commit()
        flash(request, f"Recorded: {decision}.", "success")
    except wf.WorkflowError as e:
        db.rollback()
        flash(request, str(e), "error")
    return redirect(f"/requests/{req_id}")


@router.post("/requests/{req_id}/files", dependencies=csrf)
def upload(  # type: ignore[no-untyped-def]
    req_id: int,
    request: Request,
    category: str = Form("Other"),
    line_item_id: str = Form(""),
    file: UploadFile = File(...),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    req = load_request(db, req_id, user, lock=True)
    if category not in ATTACHMENT_CATEGORIES:
        category = "Other"
    if not may_upload_category(user, req, category):
        flash(
            request,
            f"Only a Procurement Rep can attach '{category}' files; they count toward the order "
            "checklist. Use 'Quote', 'Screenshot / spec' or 'Other' for your own documents, or "
            "ask Procurement to attach it.",
            "error",
        )
        return redirect(f"/requests/{req_id}#files")
    li_id = opt_int(line_item_id)
    if li_id is not None and li_id not in {li.id for li in req.lines}:
        li_id = None
    back = f"/requests/{req_id}#line-{li_id}" if li_id else f"/requests/{req_id}#files"
    try:
        key, name, size, sha = save_upload(file)
    except UploadRejectedError as e:
        flash(request, f"Upload refused: {e}", "error")
        return redirect(back)
    if category == PHOTO_CATEGORY and image_type(path_for(key)) is None:
        path_for(key).unlink(missing_ok=True)
        flash(
            request,
            f"{name} isn't a photo the app can show. Use PNG, JPEG, GIF or WebP (a screenshot works too).",
            "error",
        )
        return redirect(back)
    att = Attachment(
        request_id=req.id,
        line_item_id=li_id,
        category=category,
        filename=name,
        content_type=file.content_type or "application/octet-stream",
        size_bytes=size,
        sha256=sha,
        storage_key=key,
        uploaded_by_id=user.id,
    )
    db.add(att)
    wf.audit(db, req, user, "file_uploaded", f"Uploaded {name} ({category})", sha256=sha, size=size)
    db.commit()
    flash(request, f"Uploaded {name}.", "success")
    return redirect(back)


@router.get("/requests/{req_id}/files/{att_id}/image")
def image(req_id: int, att_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    """Show a photo inline (thumbnails). Only files whose content really is PNG/JPEG/GIF/WebP;
    everything else is download-only, so an uploaded HTML/SVG file can never run in the app."""
    req = load_request(db, req_id, user)
    att = db.get(Attachment, att_id)
    if att is None or att.request_id != req.id or att.removed_at is not None:
        raise HTTPException(status_code=404)
    path = path_for(att.storage_key)
    mime = image_type(path)
    if mime is None:
        raise HTTPException(status_code=404)
    return FileResponse(
        path,
        media_type=mime,
        content_disposition_type="inline",
        filename=att.filename,
        headers={"Content-Security-Policy": "default-src 'none'; sandbox", "Cache-Control": "private, max-age=3600"},
    )


@router.get("/requests/{req_id}/files/{att_id}")
def download(req_id: int, att_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    req = load_request(db, req_id, user)
    att = db.get(Attachment, att_id)
    if att is None or att.request_id != req.id:
        raise HTTPException(status_code=404)
    if att.removed_at is not None and not user.is_admin:
        raise HTTPException(status_code=404)
    path = path_for(att.storage_key)
    if not path.exists():
        raise HTTPException(status_code=410, detail="File is missing from storage; tell an admin.")
    return FileResponse(
        path,
        filename=att.filename,
        media_type="application/octet-stream",
        content_disposition_type="attachment",
    )


@router.post("/requests/{req_id}/files/{att_id}/remove", dependencies=csrf)
def remove_file(  # type: ignore[no-untyped-def]
    req_id: int,
    att_id: int,
    request: Request,
    reason: str = Form(""),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    req = load_request(db, req_id, user, lock=True)
    att = db.get(Attachment, att_id)
    if att is None or att.request_id != req.id or att.removed_at is not None:
        raise HTTPException(status_code=404)
    own_draft = att.uploaded_by_id == user.id and wf.can_requestor_edit(req, user)
    if not (user.is_admin or own_draft):
        flash(request, "Files can't be removed after submission. Ask an admin.", "error")
        return redirect(f"/requests/{req_id}#files")
    att.removed_at = wf.now()
    att.removed_by_id = user.id
    att.removed_reason = reason
    wf.audit(db, req, user, "file_removed", f"Removed {att.filename}", reason=reason)
    db.commit()
    flash(request, f"Removed {att.filename} (kept in the audit record).", "success")
    return redirect(f"/requests/{req_id}#files")


@router.post("/requests/{req_id}/notes", dependencies=csrf)
def add_note(
    req_id: int,
    request: Request,
    body: str = Form(...),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):  # type: ignore[no-untyped-def]
    req = load_request(db, req_id, user, lock=True)
    if body.strip():
        db.add(Note(request_id=req.id, author_id=user.id, body=body.strip()))
        wf.audit(db, req, user, "note_added", "Note added")
        db.commit()
    return redirect(f"/requests/{req_id}#notes")


@router.get("/search")
def search(request: Request, q: str = "", user: User = Depends(current_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    query = select(PurchaseRequest)
    if q:
        like = f"%{q}%"
        query = query.where(or_(PurchaseRequest.pr_number.ilike(like), PurchaseRequest.title.ilike(like)))
    rows = [r for r in db.scalars(query.order_by(PurchaseRequest.id.desc()).limit(200)).all() if wf.can_view(r, user)]
    return render(request, "requests/search.html", user=user, rows=rows, q=q)


@router.post("/requests/{req_id}/receipts", dependencies=csrf)
async def receive(req_id: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    """Requestor confirms what arrived: one quantity box per line (negative = returned)."""
    from app import purchasing

    req = load_request(db, req_id, user, lock=True)
    f = await request.form()
    errors: list[str] = []
    qty = {}
    for li in req.lines:
        q = parse_qty(f.get(f"qty_{li.id}"), f"Line {li.position}", errors)
        if q:
            qty[li.id] = q
    received_on = parse_date(f.get("received_on"), "Received date", errors) or wf.today()
    if errors:
        flash(request, " ".join(errors), "error")
        return redirect(f"/requests/{req_id}#receiving")
    try:
        purchasing.record_receipt(
            db, req, user, qty, received_on, str(f.get("note", "")), str(f.get("on_behalf_reason", ""))
        )
        db.commit()
        flash(request, "Receipt recorded. Thank you.", "success")
    except wf.WorkflowError as e:
        db.rollback()
        flash(request, str(e), "error")
    return redirect(f"/requests/{req_id}#receiving")


@router.post("/requests/{req_id}/assets", dependencies=csrf)
async def add_assets(req_id: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    from app import purchasing

    req = load_request(db, req_id, user, lock=True)
    f = await request.form()
    items = []
    for raw in str(f.get("items", "")).splitlines():
        parts = [p.strip() for p in raw.split(",", 1)]
        if parts and parts[0]:
            items.append((parts[0], parts[1] if len(parts) > 1 else ""))
    lid = opt_int(f.get("line_item_id"))
    line = next((li for li in req.lines if li.id == lid), None)
    try:
        n = purchasing.add_assets(
            db,
            req,
            user,
            line,
            str(f.get("description", "")),
            items,
            str(f.get("location", "")),
            f.get("is_government_property") == "on",
        )
        db.commit()
        flash(request, f"Recorded {n} asset tag(s).", "success")
    except wf.WorkflowError as e:
        db.rollback()
        flash(request, str(e), "error")
    return redirect(f"/requests/{req_id}#assets")


@router.get("/me")
def my_settings(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    people = [
        u
        for u in db.scalars(select(User).where(User.is_active.is_(True)).order_by(User.display_name)).all()
        if u.id != user.id
    ]
    from app.config import get_settings

    return render(request, "me.html", user=user, people=people, today=wf.today(), local_auth=get_settings().local_auth)


@router.post("/me/delegation", dependencies=csrf)
def set_delegation(  # type: ignore[no-untyped-def]
    request: Request,
    delegate_id: str = Form(""),
    until: str = Form(""),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    errors: list[str] = []
    d = db.get(User, opt_int(delegate_id)) if opt_int(delegate_id) else None
    until_d = parse_date(until, "Last day out", errors)
    if errors:
        flash(request, " ".join(errors), "error")
        return redirect("/me")
    try:
        moved = wf.set_delegation(db, user, d, until_d, user)
        db.commit()
        flash(
            request,
            (
                f"Approvals go to {d.display_name} through {until_d}. {moved} waiting approval(s) moved."
                if d
                else "Delegation turned off."
            ),
            "success",
        )
    except wf.WorkflowError as e:
        db.rollback()
        flash(request, str(e), "error")
    return redirect("/me")


@router.get("/me/password")
def password_form(request: Request, user: User = Depends(current_user)):  # type: ignore[no-untyped-def]
    from app.config import get_settings

    if not get_settings().local_auth:
        raise HTTPException(status_code=404)
    return render(request, "password.html", user=user, errors=[])


@router.post("/me/password", dependencies=csrf)
def change_password(  # type: ignore[no-untyped-def]
    request: Request,
    current: str = Form(""),
    new: str = Form(""),
    confirm: str = Form(""),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    from app.auth import set_local_password
    from app.config import get_settings
    from app.passwords import verify_password

    if not get_settings().local_auth:
        raise HTTPException(status_code=404)
    errors: list[str] = []
    if user.password_hash and not verify_password(current, user.password_hash):
        errors.append("Your current password is incorrect.")
    if new != confirm:
        errors.append("The new passwords don't match.")
    if not errors:
        errors = set_local_password(db, user, new, actor=user, temporary=False)
    if errors:
        db.rollback()
        return render(request, "password.html", 422, user=user, errors=errors)
    db.commit()
    flash(request, "Password changed.", "success")
    return redirect("/")
