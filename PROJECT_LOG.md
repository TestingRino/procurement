# Project log

**Project:** Procurement Tracker (`procurement-dashboard`)
**Log rotation:** quarterly; archive dated entries when over 400 lines (`## Decisions` is exempt).

---

## 2026-12-14

- On-prem production can sign in without Entra (operator): `PT_REQUIRE_ENTRA=false` in `deploy/.env`, with `PT_LOCAL_AUTH=true` and the local admin settings, and no Entra settings: local accounts or Entra, never both (REQ-040, REQ-041). Updated the preflight, run sheet step 6, `env.example`, the app secrets example, the staging runbook's comparison, the production checklist, decision 4 in `docs/DECISIONS.md`, and the sign-in page text. The staging and production checks in `app/config.py` moved into helpers, which brings `_guards` under the complexity cap. 327 passed, 6 skipped on SQLite.
- End to end on the compose stack in production mode, no Entra settings: without the switch the stack refuses to start and says why; with it, the app and mailer start with the warning, and after run sheet step 8 the local admin signs in through the proxy (wrong password refused, no Microsoft button, no dev login, deep health 200). The deployment verifier's production profile passed 13 of 14; the one failure was the test certificate's 7-day life.
- Found on the way: on-prem, `compose.yml` starts the app without the image's entrypoint, so nothing created the first local admin. Step 8's command now runs `bootstrap-local-admin` (it skips itself when local accounts are off).
- Demo kit (operator: the whole system must be demonstrable with no on-prem setup or credentials): `docs/demo/` holds a walkthrough by person (five acts), `env.example` used as is by `docker run --env-file`, and fictional samples (PR Log CSV, Excel PR form, a stand-in vendor PDF). Driven end to end over HTTP against the built image: every act passed, and the post-pilot rule refused the excluded vendor even with a reason.
- Found on the way, each fixed test first: SQLite in rollback-journal mode failed pages with "database is locked" for the first ~20 s while the mail sender sent the demo's ~80 queued emails beside two web workers (now WAL, REQ-051); the sample PR Log reused a demo history number (D52-26), so the import skipped it (renumbered; the test now imports on top of the demo data); three walkthrough steps were wrong against the screens (approver pick at submit, vendor size before ordering, labels) and were corrected.
- `PT_PILOT_ORDER_OVERRIDE` (operator D31, REQ-029): on unless set, today's behaviour; false at pilot exit makes an excluded or expired vendor a hard block, and Flag and Review keep the reasoned override. The request page says which can be overridden.
- `deploy/env.example` lists every setting (REQ-052 checks it against the code). `docs/PRODUCTION-CHECKLIST.md` gained § Pilot exit: sign-in without Entra and the order override, each with its switch and evidence.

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
- SAM.gov vendor register (branch `feat/sam-register`, REQ-020 to REQ-028). `app/sam/` holds the vendor-check client and rules (copied, plus a guard: the live getter fetches only https sam.gov URLs, because the PDF link comes from the API response). Each check is a `vendor_checks` row with its evidence in upload storage; on PostgreSQL the app role can only read and add check rows (as for the audit history), and every check also writes an audit event. Migration 0009, after the security branch's 0008; checked on PostgreSQL 16.10 (owner up, down and up; a check as the app role; changes refused).
- Order gate: Review and Flag both need the override with a reason, one control rather than two. A vendor marked excluded or with an expired registration, previously a hard block, is now overridable too (pilot decision below). The automated security review flagged this; it stands for the pilot.
- Daily re-check runs in the mail worker: a few vendors per pass, within the daily limit, stopping at the first failed lookup.
- Integrated test of the three branches together (`feat/sam-register` 355868b, image built at cb659ca, same app code) on a throwaway compose stack started from empty volumes: run sheet step 8 commands as the app role, then five scenarios through the browser path (request lifecycle to closed; separation of duties; SAM.gov register and order gate; imports and upload limits; operations: app-role refusals, deep health, mail, worker check evidence, proxy after an app restart, `backup.sh`, `restore-drill.sh` with its defaults, `verify_deployment.py` staging 17 of 17). All pass on the final run. Demo data only; live SAM.gov, Entra, SMTP and a real log store and monitoring were not exercised.
- The integrated test found nine defects, each fixed test first: the app role could not read the schema version (REQ-007); the restore drill's default file check (REQ-010); proxy 502 after an app restart (REQ-011); the verifier ignored `--cafile` for the certificate (REQ-012); the mailer's health check never loaded its settings (REQ-013); the database health check could pass during first-start initialization (REQ-014); worker SAM.gov evidence was not on the shared volume (REQ-026); a new UEI or CAGE kept the old result (REQ-023); demo vendors were missing from the fictional SAM.gov data (REQ-028). Four had been present since the import.
- Suites on the final commits: SQLite 313 passed, 6 skipped; PostgreSQL 16.10 318 passed, 1 skipped; plus 2 tests from the import that failed between 7 pm and midnight Eastern, here and on `main`, because business dates were UTC dates (fixed below).
- Business dates fixed (branch `fix/business-dates`, REQ-015): dates in `PT_TIMEZONE` (America/Chicago), not UTC, wherever the app takes today's date or turns a stored timestamp into a date (fiscal year, business days, need-by checks, SAM.gov expiry, exports). 318 passed, 6 skipped on SQLite with the machine clock in New York, UTC and Tokyo.
- Open: the app and mailer containers need outbound HTTPS to `*.sam.gov` without TLS inspection (runbook step 6); the SAM.gov key's lifetime is unknown.

---

## 2026-12-06

- Read-only security, quality and standards review of the imported code. Findings are held outside the repo until they are fixed; each fix is logged here as it lands.

---

## Decisions

One block per decision, newest first.

### 2026-12-14 - Pilot order override is a setting
**Chose:** `PT_PILOT_ORDER_OVERRIDE` in the server's `deploy/.env`, on unless set (the operator, D31). Off: a vendor marked excluded or with an expired registration can't be ordered from; Flag and Review keep the reasoned override.
**Rejected:** a code change at pilot exit (a release just to close the pilot); turning the whole override off (Flag and Review prompt a person and still need a way forward).
**Why:** demo first (operator, 2026-12-14): concessions close with a switch, tracked in `docs/PRODUCTION-CHECKLIST.md` § Pilot exit.

### 2026-12-14 - On-prem production may sign in without Entra
**Chose:** `PT_REQUIRE_ENTRA=false` in the server's `deploy/.env` lets production use local accounts (the operator, "for now"), so only the server's administrator can turn it on. Off by default; every other production rule stays.
**Rejected:** running the server as `PT_ENV=staging` (also drops the https, PostgreSQL and demo-data rules); letting `PT_LOCAL_AUTH=true` alone allow it (one line copied from staging would weaken production); Entra and local accounts both on in production (two ways into the same accounts, one without multi-factor sign-in; raised by the automated security review); a setting in the admin pages (any app admin could change it).
**Cost:** local accounts have no multi-factor sign-in, and the admin knows each temporary password until its owner changes it. The app and the preflight warn at every start.

### 2026-12-10 - Business dates in America/Chicago
**Chose:** business dates are dates in `PT_TIMEZONE`, set to America/Chicago (the operator); required in staging and production so a deployment cannot fall back to UTC unnoticed. Timestamps stay UTC and are shown labelled UTC.
**Rejected:** UTC dates (evening work got the next day's date and fiscal year); the server's local zone (containers run in UTC).
**Why:** order, receipt and payment dates and fiscal years are records the office reads by its own calendar.

### 2026-12-10 - The orderer may close the request
**Chose:** the admin who placed an order may close the request (the operator).
**Rejected:** barring the orderer from closing as well as receiving and paying (REQ-004).
**Why:** a request closes only after someone else has received it and finance has paid it, and closing moves no money.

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
