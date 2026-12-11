# Project log

**Project:** Procurement Tracker (`procurement-dashboard`)
**Log rotation:** quarterly; archive dated entries when over 400 lines (`## Decisions` is exempt).

---

## 2026-12-10

- Plan accepted by the operator: fixes for the 2026-12-06 security review, workspace coding standards, and a SAM.gov vendor register reusing the standalone vendor-check tool.
- Project conda env `procurement-dashboard` created (Python 3.12, hash-locked requirements, `pytest-cov`). Baseline: 214 passed, 3 skipped.
- Added `CLAUDE.md`, this log and `CHANGELOG.md`.
- `ruff format` over the whole repo, one commit (97b53c6): 46 files, no behaviour change. After formatting, 7 files are over 500 lines and 99 functions over 20; these are guidelines, met as code is touched.
- `app/web/admin.py` (1,638 lines) split into the `app/web/admin/` package, one module per section on one shared router (b3da209). The same 86 routes, handlers and dependencies; all 63 functions identical apart from four helper renames.
- `app/purchasing.py` (808 lines) split into the `app/purchasing/` package (`common`, `procedure`, `ordering`, `fulfilment`, `views`); the package re-exports every public name, so callers are unchanged. All 31 functions identical apart from three helpers losing their underscore (`effective_status`, `require_procurement`, `require_working`). 214 passed, 3 skipped; purchasing coverage 90%.
- Fixes for the 2026-12-06 review (branch `fix/security-review`, REQ-001 to REQ-009, by a background agent and reviewed by this session): requestor-held approval steps go unassigned; Excel upload caps; no self-granted approval authority (`app/authority.py`), including through accounts whose password the admin set; the orderer cannot receive or pay; data-only database role `pt_app` with migration 0008; Entra tenant check. 258 passed, 4 skipped on SQLite; the same suite on PostgreSQL 16.10 passes, and the role grants were checked on a live database (the app role cannot change or disable the audit history). The integrated test on the full compose stack (logged with the SAM.gov register, which includes this branch) found and fixed six deployment defects (REQ-007, REQ-010 to REQ-014).
- Behaviour changes for users: a Project Lead who requests now waits for an admin to reassign the lead step; an admin in the threshold, PO review or category review group cannot save those settings; with a single admin, that admin cannot mark paid an order they placed. The staging runbook now says to give a new tester roles and groups before setting their temporary password.

---

## 2026-12-06

- Read-only security, quality and standards review of the imported code. Findings are held outside the repo until they are fixed; each fix is logged here as it lands.

---

## Decisions

One block per decision, newest first.

### 2026-12-10 - Split oversized modules as they are touched
**Chose:** split `app/web/admin.py` and `app/purchasing.py` before adding features; small security fixes go in place; other oversized modules are split when work reaches them. File and function size are guidelines.
**Rejected:** bringing the whole codebase within the limits first (7 modules, 99 functions, about 2 extra days and a full freeze on other work).
**Why:** the security fixes and the register should not wait on a refactor of code they do not touch.

### 2026-12-10 - Order override available for every SAM.gov Flag during the pilot
**Chose:** the order gate blocks on Flag and asks for acknowledgement on Review, but a user can override any result, including an active exclusion, with a reason recorded in the audit trail (operator).
**Rejected:** a hard block on active exclusions now; the operator wants the override everywhere for the pilot.
**Why:** pilot use. If the tool is accepted at pilot exit, remove the override for active exclusions at least (FAR 9.405).

### 2026-12-10 - SAM.gov code copied in from vendor-check
**Chose:** copy `sam.py`, `assess.py` and `demo.py` from the standalone vendor-check tool into `app/sam/`; vendor-check stays as the standalone demo tool. Results go in an append-only `vendor_checks` table.
**Rejected:** packaging vendor-check as a dependency (versioning across two repos for about 275 lines); running vendor-check on an Excel vendor log alongside the app (two registers that drift).
**Why:** the database is the register; no new dependencies.

### 2026-12-10 - SAM.gov PDF reports stay required
**Chose:** the SAM Entity Information and Exclusions PDFs stay required attachments; automatic checks fill in the dates and status.
**Rejected:** treating the saved API responses as the evidence, until auditors confirm they accept them.
**Why:** audit acceptance of API evidence is unconfirmed.

### 2026-12-10 - This app replaces the SharePoint PR tracker
**Chose:** this app replaces the SharePoint PR tracker (pending the procurement owner's confirmation). Fix the review's findings; remove corporate names from tracked files; separate database roles and sign-in by Entra object ID before go-live.
**Rejected:** extending the SharePoint tracker; a mock SharePoint demo. The cutover plan waits for the tracker data.
**Why:** the app already covers the procedure end to end.
