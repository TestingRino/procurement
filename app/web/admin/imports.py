"""Admin Deltek import of projects and accounts."""

from __future__ import annotations

import hashlib
import secrets
from pathlib import Path
from typing import Any

from fastapi import Depends, Form, Request
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile as StarletteUploadFile

from app import history_import, importer
from app import workflow as wf
from app.auth import admin_user
from app.config import get_settings
from app.db import get_db
from app.models import (
    CostType,
    User,
)
from app.web.admin.shared import (
    csrf,
    router,
)
from app.web.common import (
    flash,
    redirect,
    render,
)

# --------------------------------------------------------------------------- Deltek import


IMPORT_SESSION_KEY = "pending_import"


def _import_dir() -> Path:
    d = get_settings().upload_dir / "imports"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _import_options(f: Any) -> tuple[str, CostType | None, bool]:
    kind = str(f.get("kind", ""))
    ct_raw = str(f.get("default_cost_type", ""))
    ct = CostType(ct_raw) if ct_raw in ("direct", "indirect") else None
    return kind, ct, f.get("deactivate_missing") == "on"


@router.get("/import")
def import_form(request: Request, user: User = Depends(admin_user)):  # type: ignore[no-untyped-def]
    return render(request, "admin/import.html", user=user, plan=None)


@router.post("/import/preview", dependencies=csrf)
async def import_preview(request: Request, user: User = Depends(admin_user), db: Session = Depends(get_db)):  # type: ignore[no-untyped-def]
    f = await request.form()
    upload = f.get("file")
    kind, ct, deactivate = _import_options(f)
    close_completed = f.get("close_completed") == "on"
    if not isinstance(upload, StarletteUploadFile) or not upload.filename:
        flash(request, "Choose the file to import.", "error")
        return redirect("/admin/import")
    data = await upload.read(get_settings().upload_max_bytes + 1)
    if len(data) > get_settings().upload_max_bytes:
        flash(request, "The file is too large. Filter the Deltek export (e.g. active projects only).", "error")
        return redirect("/admin/import")
    try:
        rows = (
            history_import.read_pr_log(upload.filename, data)
            if kind == "pr_log"
            else importer.read_table(upload.filename, data)
        )
        if kind == "pr_log":
            plan = history_import.plan_pr_log(db, rows, close_completed=close_completed)
        else:
            plan = importer.plan_import(db, kind, rows, default_cost_type=ct, deactivate_missing=deactivate)
    except importer.ImportFileError as e:
        flash(request, str(e), "error")
        return redirect("/admin/import")
    finally:
        db.rollback()  # planning never writes, but make sure
    # Keep the exact file so "Apply" imports what was previewed; it stays as the import record.
    token = secrets.token_hex(16)
    suffix = Path(upload.filename).suffix.lower()
    (_import_dir() / f"{token}{suffix}").write_bytes(data)
    request.session[IMPORT_SESSION_KEY] = {
        "token": token,
        "suffix": suffix,
        "filename": upload.filename[:200],
        "kind": kind,
        "cost_type": ct.value if ct else "",
        "deactivate": deactivate,
        "close_completed": close_completed,
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    return render(request, "admin/import.html", user=user, plan=plan, pending=request.session[IMPORT_SESSION_KEY])


@router.post("/import/apply", dependencies=csrf)
def import_apply(
    request: Request, token: str = Form(""), user: User = Depends(admin_user), db: Session = Depends(get_db)
):  # type: ignore[no-untyped-def]
    pending = request.session.get(IMPORT_SESSION_KEY)
    if not pending or pending.get("token") != token or not token.isalnum():
        flash(request, "That preview has expired. Upload the file again.", "error")
        return redirect("/admin/import")
    path = _import_dir() / f"{token}{pending['suffix']}"
    data = path.read_bytes()
    ct = CostType(pending["cost_type"]) if pending["cost_type"] else None
    try:
        rows = (
            history_import.read_pr_log(pending["filename"], data)
            if pending["kind"] == "pr_log"
            else importer.read_table(pending["filename"], data)
        )
        if pending["kind"] == "pr_log":
            plan = history_import.apply_pr_log(
                db, rows, user, pending["filename"], close_completed=pending.get("close_completed", True)
            )
        else:
            plan = importer.apply_import(
                db, pending["kind"], rows, default_cost_type=ct, deactivate_missing=pending["deactivate"]
            )
    except importer.ImportFileError as e:
        db.rollback()
        flash(request, str(e), "error")
        return redirect("/admin/import")
    summary = {a: plan.count(a) for a in ("add", "update", "deactivate", "unchanged", "skip")}
    wf.audit(
        db,
        None,
        user,
        "reference_imported",
        f"Imported {pending['kind']} from {pending['filename']}: " + ", ".join(f"{v} {k}" for k, v in summary.items()),
        file=pending["filename"],
        sha256=pending["sha256"],
        stored_as=path.name,
        columns=plan.columns,
        changes=[
            f"{c.action} {c.number}: {'; '.join(c.details)}"
            for c in plan.changes
            if c.action in ("add", "update", "deactivate")
        ][:500],
    )
    db.commit()
    request.session.pop(IMPORT_SESSION_KEY, None)
    flash(
        request,
        f"Import done: {summary['add']} added, {summary['update']} updated, {summary['deactivate']} deactivated, "
        f"{summary['skip']} skipped.",
        "success",
    )
    return redirect("/admin?status=" if pending["kind"] == "pr_log" else f"/admin/reference#{pending['kind']}")
