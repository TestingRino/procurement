"""One ZIP per purchase request for auditors: a readable summary, the full history, every file
(including ones removed in the app), and a SHA-256 manifest of the ZIP's contents."""

from __future__ import annotations

import csv
import hashlib
import io
import zipfile
from pathlib import PurePath

from app.models import PurchaseRequest
from app.storage import path_for
from app.web.common import templates


def _safe(name: str) -> str:
    return "".join(c for c in PurePath(name).name if c.isalnum() or c in "._-()")[:150] or "file"


def build_zip(req: PurchaseRequest) -> bytes:
    entries: list[tuple[str, bytes]] = []
    missing: list[str] = []
    for a in req.attachments:
        folder = "files/removed" if a.removed_at else "files"
        p = path_for(a.storage_key)
        if p.exists():
            entries.append((f"{folder}/{a.id}-{_safe(a.filename)}", p.read_bytes()))
        else:
            missing.append(a.filename)

    hist = io.StringIO()
    w = csv.writer(hist)
    w.writerow(["when_utc", "who", "action", "summary", "details"])
    for e in req.events:
        w.writerow([e.at.isoformat(), e.actor.display_name if e.actor else "system", e.action, e.summary, e.details])
    entries.insert(0, ("history.csv", hist.getvalue().encode()))

    summary = templates.get_template("audit/summary.html").render(req=req, missing=missing)
    entries.insert(0, ("summary.html", summary.encode()))

    manifest = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in entries)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name, data in entries:
            z.writestr(name, data)
        z.writestr("manifest.sha256", manifest)
    return buf.getvalue()
