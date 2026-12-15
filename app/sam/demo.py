"""Offline stand-in for SAM.gov, answering from the fictional records in demo/ (REQ-009).

Responses keep the documented v4 shape, so the rest of the tool runs unchanged.
"""

import json
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from app.sam.sam import ENTITY_PATH, EXCLUSION_PATH, Getter

DATA = Path(__file__).resolve().parent / "demo"
RELATIVE_DATE = re.compile(r"^([+-]\d+)d$")
NAME_PARAMS = {"legalBusinessName", "exclusionName"}
# API path -> (data file, list key, identity section, {query param: identity field})
SOURCES = {
    ENTITY_PATH: ("entities.json", "entityData", "entityRegistration",
                 {"ueiSAM": "ueiSAM", "cageCode": "cageCode", "legalBusinessName": "legalBusinessName"}),
    EXCLUSION_PATH: ("exclusions.json", "excludedEntity", "exclusionIdentification",
                    {"ueiSAM": "ueiSAM", "cageCode": "cageCode", "exclusionName": "entityName"}),
}  # fmt: skip


def _resolve(value: Any, today: date) -> Any:
    """Turn '+200d' style values into ISO dates counted from today."""
    if isinstance(value, dict):
        return {k: _resolve(v, today) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve(v, today) for v in value]
    found = RELATIVE_DATE.match(value) if isinstance(value, str) else None
    return (today + timedelta(days=int(found[1]))).isoformat() if found else value


def _match(ids: dict, params: dict[str, str], fields: dict[str, str]) -> bool:
    for param, field in fields.items():
        if param in params:
            want, have = params[param].casefold(), str(ids.get(field) or "").casefold()
            return want in have if param in NAME_PARAMS else want == have
    return False


PDF_OBJECTS = [
    b"<< /Type /Catalog /Pages 2 0 R >>",
    b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
    b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
    b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
]  # fmt: skip


def _pdf(lines: list[str]) -> bytes:
    """A one-page PDF with the given lines of plain text (no parentheses)."""
    text = " ".join(f"({line}) Tj 0 -18 Td" for line in lines)
    stream = f"BT /F1 12 Tf 72 720 Td {text} ET".encode()
    content = b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream)
    objects = [*PDF_OBJECTS[:3], content, PDF_OBJECTS[3]]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref, size = len(out), len(objects) + 1
    out += b"xref\n0 %d\n0000000000 65535 f \n" % size
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        size,
        xref,
    )
    return bytes(out)


def _answer(data: dict, url: str, params: dict[str, str]) -> tuple[int, bytes]:
    if url.endswith(".pdf"):
        name = url.rsplit("/", 1)[-1]
        return 200, _pdf(["DEMO - fictional reps and certs", "Not a SAM.gov document", name])
    path = urlsplit(url).path
    if path not in SOURCES:
        return 404, b"not found"
    _, key, section, fields = SOURCES[path]
    hits = [r for r in data[path][key] if _match(r[section], params, fields)]
    body = {"totalRecords": len(hits), key: hits[:10]}
    body["links"] = {"selfLink": f"{url}?{urlencode(params)}"}
    return 200, json.dumps(body).encode()


def getter(today: date) -> Getter:
    """Return a getter that answers entity, exclusion and PDF requests from demo data."""
    data = {path: _resolve(json.loads((DATA / src[0]).read_text()), today) for path, src in SOURCES.items()}
    return lambda url, params: _answer(data, url, params)
