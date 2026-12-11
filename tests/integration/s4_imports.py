"""Scenario 4: imports and exports through the web pages.

- PR Log history import: preview, apply, and a re-import that skips what is already there.
- Upload caps: a 26 MB file and an .xlsx that unpacks past 150 MB are refused with a clear message.
- Projects import: a new project with its project lead.
- Exports: PR Log CSV carries the new rows; reports page opens."""

import csv
import io
import json
import re
import sys
import zipfile

from drv import ScenarioError, Session, forms, log, sign_in

HDR = [
    "PR NO.",
    "PR DATE",
    "REQUESTOR (LAST NAME, FIRST NAME)",
    "PR TOTAL",
    "PO NO.",
    "FINAL ORDER AMOUNT",
    "DIFFERENCE",
    "VENDOR",
    "BUSINESS SIZE CLASSIFICATION (LB/SB/SDB/WOSB/HZ/VO/SDVO)",
    "DESCRIPTION",
    "PROGRAM NAME",
    "PROJECT NO.",
    "ACCOUNT NO.",
    "ORDER RECEIVED DATE(S)",
    "STATUS/NOTES",
    "METHOD ORDERED BY",
    "CONFIRMATION NO.",
    "PROCESSED BY (PROCUREMENT REP LAST NAME)",
]
ROWS = [
    [
        "D90-26",
        "11/2/26",
        "Requestor, Riley",
        "1200",
        "",
        "1200",
        "0",
        "CDW Government",
        "LB",
        "INTEG-4 imported monitors",
        "SDA",
        "240010.00.1001.AB.00",
        "5000-400-100",
        "11/9/26",
        "",
        "Online",
        "",
        "Finance",
    ],
    [
        "I91-26",
        "11/3/26",
        "Requestor, Riley",
        "310",
        "",
        "310",
        "0",
        "Bossier Office Supply",
        "WOSB",
        "INTEG-4 imported chairs",
        "",
        "",
        "8050-300-300",
        "11/10/26",
        "",
        "P-Card",
        "",
        "Finance",
    ],
]

_N = __import__("random").randint(100, 899)
ROWS[0][0], ROWS[1][0] = f"D{_N}-26", f"I{_N + 1}-26"


def upload(sess: Session, kind: str, name: str, content: bytes, step: str, ok: bool | None = True):
    f = sess.form("/admin/import", r"/admin/import/preview")
    code, fl, html = sess.post(
        f.action, f.data(kind=kind), files={"file": (name, content, "application/octet-stream")}, step=step
    )
    errors = [m for k, m in fl if k == "error"] or re.findall(r'class="(?:flash )?error"[^>]*>([^<]+)', html)
    if ok is True and (errors or code >= 400):
        raise ScenarioError(f"{step}: HTTP {code} {errors[:2]}")
    if ok is False and not (errors or code >= 400):
        raise ScenarioError(f"{step}: expected a refusal, got HTTP {code}")
    return code, errors, html


def apply(sess: Session, html: str, step: str) -> list[str]:
    f = next(x for x in forms(html) if x.action == "/admin/import/apply")
    _, fl, _ = sess.post(f.action, f.data(), step=step)
    return [m for _, m in fl]


def prlog_import(frankie: Session) -> dict:
    """Preview and apply two PR Log rows; importing the same file again changes nothing."""
    buf = io.StringIO()
    csv.writer(buf).writerows([HDR, *ROWS])
    data = buf.getvalue().encode()
    _, _, html = upload(frankie, "pr_log", "integ-prlog.csv", data, "PR Log preview")
    first = apply(frankie, html, "PR Log apply")
    _, _, html = upload(frankie, "pr_log", "integ-prlog.csv", data, "PR Log preview again")
    flat = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
    again = re.search(r"Add: \d+ .*?Skipped: \d+", flat).group(0)
    if not any("2 added" in m for m in first) or "Add: 0" not in again or "Skipped: 2" not in again:
        raise ScenarioError(f"PR Log import: first {first}; again {again}")
    return {"prlog_first": first, "prlog_again": again}


def upload_caps(frankie: Session) -> dict:
    """A 26 MB file and an .xlsx that unpacks past 150 MB are refused before parsing."""
    big = b"x" * (26 * 1024 * 1024)
    code, errs, _ = upload(frankie, "pr_log", "big.csv", big, "26 MB upload (refuse)", ok=False)
    out = {"big_upload": (code, errs[:1])}
    bomb = io.BytesIO()
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as z:
        types = '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>'
        z.writestr("[Content_Types].xml", types)
        z.writestr("xl/worksheets/sheet1.xml", b"<a>" + b"0" * (160 * 1024 * 1024) + b"</a>")
    step = "xlsx unpacking past 150 MB (refuse)"
    code, errs, _ = upload(frankie, "pr_log", "bomb.xlsx", bomb.getvalue(), step, ok=False)
    out["zip_bomb"] = (len(bomb.getvalue()), code, errs[:1])
    return out


def projects_import(bailey: Session) -> list[str]:
    """A new project from a Deltek-style CSV, with its project lead."""
    proj = b"Project ID,Project Name,Project Lead Email\nINTEG-P1,Integration project,projlead@example.com\n"
    _, _, html = upload(bailey, "projects", "integ-projects.csv", proj, "projects import preview")
    result = apply(bailey, html, "projects import apply")
    row = re.search(r"INTEG-P1.*?</tr>", bailey.get("/admin/reference").text, re.S)
    if not (row and re.search(r'name="project_lead_id".*?<option value="\d+" selected>Pat', row.group(0), re.S)):
        raise ScenarioError(f"projects import: INTEG-P1 does not have Pat as its lead ({result})")
    return result


def main() -> dict:
    frankie, bailey = sign_in("finance@example.com"), sign_in("buyer@example.com")
    out = prlog_import(frankie) | upload_caps(frankie)
    out["projects_import"] = projects_import(bailey)
    pr_csv = frankie.get("/admin/export/pr-log.csv").text
    out["csv_has_rows"] = all(s in pr_csv for s in ("INTEG-1 three rugged laptops", "INTEG-4 imported monitors"))
    frankie.get("/admin/reports")
    if not out["csv_has_rows"]:
        raise ScenarioError("PR Log CSV is missing the new rows")
    log(who="scenario4", step="summary", http=200, flash=[], **{k: str(v) for k, v in out.items()})
    return out


if __name__ == "__main__":
    try:
        print("PASS", json.dumps(main(), default=str))
    except ScenarioError as e:
        print("FAIL", e)
        sys.exit(1)
