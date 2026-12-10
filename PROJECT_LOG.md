# Project log

**Project:** Procurement Tracker (`procurement-dashboard`)
**Log rotation:** quarterly; archive dated entries when over 400 lines (`## Decisions` is exempt).

---

## 2026-12-10

- Plan accepted by the operator: security fixes from the 2026-12-06 review, workspace standards, and a SAM.gov vendor register reusing `../procurement/vendor-check/`. Plan and numbered deliverables live in the workspace vault (project note `procurement-dashboard`).
- Project conda env `procurement-dashboard` created (Python 3.12, hash-locked requirements, `pytest-cov` for the merge gate). Baseline: 214 passed, 3 skipped.
- Added `CLAUDE.md`, this log and `CHANGELOG.md`.
- Found: the merge gate refused any changed file over 500 lines or touched function over 20 lines, even with operator approval. After formatting, 7 files are over 500 lines and 99 functions are over 20. The operator is turning those hard limits into guidelines across the workspace tooling, rather than conforming the whole codebase first (D15, no).
- `ruff format` over the whole repo, one commit (97b53c6): 46 files, no behaviour change.
- `app/web/admin.py` (1,638 lines) split into the `app/web/admin/` package, one module per section on one shared router (b3da209). The same 86 routes, handlers and dependencies; all 63 functions identical apart from four helper renames.
- `app/purchasing.py` (808 lines) split into the `app/purchasing/` package (`common`, `procedure`, `ordering`, `fulfilment`, `views`); the package re-exports every public name, so callers are unchanged. All 31 functions identical apart from three renames (`effective_status`, `require_procurement`, `require_working` lose their underscore). 214 passed, 3 skipped; purchasing coverage 90%.

---

## 2026-12-06

- Read-only review of the imported code: security, quality and standards, plus a gap analysis against the earlier scoping in `../procurement`. Findings H1 and M1–M6 and the standards gaps are recorded in the vault plan note; none fixed yet.

---

## Decisions

One block per decision, newest first.

### 2026-12-10 - Split oversized modules as they are touched
**Chose:** split `app/web/admin.py` (vendor pages out) and `app/purchasing.py` before adding features; small security fixes go in place; other oversized modules are split when work reaches them (operator D12). File and function size are guidelines, not gate failures (operator, workspace-wide).
**Rejected:** bringing the whole codebase within the limits first (7 modules, 99 functions, about 2 extra days and a full freeze for the other developer; operator D15).
**Why:** the security fixes and the register do not wait on a refactor of code they do not touch.

### 2026-12-10 - Order override available for every SAM.gov Flag during the pilot
**Chose:** the order gate blocks on Flag and asks for acknowledgement on Review, but a user can override any result, including an active exclusion, with a reason recorded in the audit trail (operator D10, D13).
**Rejected:** a hard block on active exclusions now; the operator wants the override everywhere for the pilot.
**Why:** pilot use. If the tool is accepted at pilot exit, remove the override for active exclusions at least (FAR 9.405).

### 2026-12-10 - SAM.gov code copied in from vendor-check
**Chose:** copy `sam.py`, `assess.py` and `demo.py` from `../procurement/vendor-check/` into `app/sam/`; vendor-check stays as the standalone demo tool (operator D8). Results go in an append-only `vendor_checks` table (D9).
**Rejected:** packaging vendor-check as a dependency (versioning across two repos for about 275 lines); running vendor-check on the Excel vendor log alongside the app (two registers that drift).
**Why:** the database is the register; no new dependencies.

### 2026-12-10 - SAM.gov PDF reports stay required
**Chose:** the SAM Entity Information and Exclusions PDFs stay required attachments; automatic checks fill the dates and status (operator D11).
**Rejected:** treating the saved API responses as the evidence, until auditors confirm they accept them.
**Why:** audit acceptance of API evidence is unconfirmed.

### 2026-12-10 - Custom app is the chosen path
**Chose:** this app replaces the SharePoint PR tracker (operator D1, pending the procurement owner's confirmation). Security fixes H1, M1, M2 and the format pass (D2), scrub and republish (D3), separate database roles and Entra `oid` sign-in before go-live (D4).
**Rejected:** extending the SharePoint tracker; a mock SharePoint demo (D7). Cutover plan waits for the tracker data (D5).
**Why:** the app already covers the procedure end to end.
