"""Attachment storage on a local (or mounted) filesystem.

Files are stored under random names, never the uploaded filename, and always served back
as downloads (Content-Disposition: attachment) so a malicious HTML/SVG upload cannot run
in the app's origin.
"""

from __future__ import annotations

import hashlib
import secrets
from pathlib import Path, PurePath

from fastapi import UploadFile

from app.config import get_settings


class UploadRejectedError(Exception):
    pass


def _safe_name(name: str) -> str:
    base = PurePath(name.replace("\\", "/")).name.strip() or "file"
    keep = "".join(c for c in base if c.isalnum() or c in " ._-()")
    return keep[:200] or "file"


def save_upload(upload: UploadFile) -> tuple[str, str, int, str]:
    """Write the upload to disk. Returns (storage_key, safe_filename, size, sha256)."""
    s = get_settings()
    filename = _safe_name(upload.filename or "file")
    ext = Path(filename).suffix.lower()
    if ext not in s.allowed_extensions:
        raise UploadRejectedError(
            f"'{ext or 'no extension'}' files are not accepted. Allowed: {', '.join(sorted(s.allowed_extensions))}"
        )
    s.upload_dir.mkdir(parents=True, exist_ok=True)
    key = secrets.token_hex(16)
    path = s.upload_dir / key
    digest = hashlib.sha256()
    size = 0
    try:
        with path.open("xb") as out:
            while chunk := upload.file.read(1024 * 1024):
                size += len(chunk)
                if size > s.upload_max_bytes:
                    raise UploadRejectedError(
                        f"File is larger than the {s.upload_max_bytes // (1024 * 1024)} MB limit."
                    )
                digest.update(chunk)
                out.write(chunk)
        if size == 0:
            raise UploadRejectedError("The file is empty.")
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return key, filename, size, digest.hexdigest()


# Recognised by content, never by file name or the browser's claimed type.
_IMAGE_SIGNATURES = [
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
]


def image_type(path: Path) -> str | None:
    """The image's real type if the stored file is a PNG, JPEG, GIF or WebP; otherwise None."""
    try:
        with path.open("rb") as f:
            head = f.read(16)
    except OSError:
        return None
    for sig, mime in _IMAGE_SIGNATURES:
        if head.startswith(sig):
            return mime
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def save_bytes(data: bytes) -> tuple[str, int, str]:
    """Store bytes the app produced itself (e.g. a picture taken from an imported Excel form).
    Returns (storage_key, size, sha256)."""
    s = get_settings()
    s.upload_dir.mkdir(parents=True, exist_ok=True)
    key = secrets.token_hex(16)
    with (s.upload_dir / key).open("xb") as out:
        out.write(data)
    return key, len(data), hashlib.sha256(data).hexdigest()


def verify_attachments(db, *, quick: bool = False) -> tuple[int, list[str], list[str]]:  # type: ignore[no-untyped-def]
    """Check every stored file against its database row. Returns (files checked, problems, orphans).

    Problems: the file is missing, its size differs, or (unless `quick`) its SHA-256 differs from the one
    recorded at upload. Soft-deleted attachments are checked too: the app keeps those files for the audit
    file. Orphans are files in the upload folder that no attachment row refers to: harmless leftovers
    (for example a file saved just after a backup's database dump), reported for information."""
    from sqlalchemy import select

    from app.models import Attachment

    problems: list[str] = []
    known: set[str] = set()
    checked = 0
    for a in db.scalars(select(Attachment).order_by(Attachment.id)):
        known.add(a.storage_key)
        label = f"attachment {a.id} '{a.filename}' (request {a.request_id})"
        try:
            path = path_for(a.storage_key)
        except ValueError:
            problems.append(f"{label}: invalid storage key")
            continue
        checked += 1
        if not path.is_file():
            problems.append(f"{label}: file is MISSING from storage")
        elif path.stat().st_size != a.size_bytes:
            problems.append(f"{label}: size is {path.stat().st_size}, expected {a.size_bytes}")
        elif not quick:
            digest = hashlib.sha256()
            with path.open("rb") as f:
                while chunk := f.read(1024 * 1024):
                    digest.update(chunk)
            if digest.hexdigest() != a.sha256:
                problems.append(f"{label}: checksum does not match what was uploaded (file changed or damaged)")
    folder = get_settings().upload_dir
    orphans = (
        sorted(p.name for p in folder.iterdir() if p.is_file() and not p.name.startswith(".") and p.name not in known)
        if folder.is_dir()
        else []
    )
    return checked, problems, orphans


def path_for(key: str) -> Path:
    if not key.isalnum():
        raise ValueError("bad storage key")
    return get_settings().upload_dir / key
