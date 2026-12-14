# Decisions

Status: DECIDED, DECIDED (default) = chosen by the builder and not yet confirmed by the owner,
or OPEN. Change a row by pull request.

| # | Decision | Status | Value | Notes |
|---|---|---|---|---|
| 1 | Platform | DECIDED | Custom web app (not Power BI / Power Apps) | Owner direction: run and host our own tools |
| 2 | Hosting | DECIDED | On-prem vSphere, Ubuntu 24.04 VM, Docker Compose | Inside the corporate boundary; reuses the ATO repo's hardening and ConMon |
| 3 | Stack | DECIDED | Python 3.12 + FastAPI + server-rendered HTML + htmx | Matches the ATO repo's Python tooling; minimal JavaScript, small dependency tree |
| 4 | Sign-in | DECIDED (default) | Entra ID (GCC High, `login.microsoftonline.us`) OIDC; admin = Entra app roles | Requires an app registration (run sheet step 1). Until it exists, `PT_REQUIRE_ENTRA=false` in the server's `deploy/.env` allows local accounts in production (operator, 2026-12-14) |
| 5 | Direct routing | DECIDED | Project Lead → Program Lead → Finance | Leads are set per project by admins |
| 6 | Indirect routing | DECIDED | HR / Executive → Finance, in sequence | Owner: "several in sequence". Default is two groups; edit in Admin → Routing |
| 7 | Dollar threshold | DECIDED | Configurable amount adds an Executive group step | **Amount not set yet**: blank = off. Finance should set it |
| 8 | Max approvers | DECIDED | 4 per request per round | Enforced in routing config, chain building and admin "add step" |
| 9 | Charge account level | DECIDED (default) | One cost type, project and account **per request**, not per line | The old form allowed a different account per line. Split a mixed purchase into two requests. See OPEN-1 |
| 10 | PR number | DECIDED (default) | Assigned automatically at first submission: `NNN-YY`, fiscal year starting in July | Matches `001-27` dated 2026-07-02 in the PR Log. Admins can override it |
| 11 | Cost increases after approval | DECIDED | Re-approval when the amount (highest of request total, final order amount, net invoices) is **more than 15%** above the approved amount; afterwards the request returns to its prior status | Owner, 2026-11-10. Tolerance editable in Admin → Routing. A rejected increase blocks ordering, paying and closing until fixed |
| 12 | File storage | DECIDED (default) | Local Docker volume on the VM, soft delete only | Back up with the VM. See OPEN-3 for virus scanning |
| 13 | Email | DECIDED (default) | SMTP via the corporate relay, sent from an outbox table | If the mail server is down, messages stay queued and are retried every 30 seconds for as long as it takes; an outage loses nothing. A single refused or malformed message is tried 5 times, then marked failed (Admin → Email shows why) without blocking the others |
| 14 | Historic PR Log | DECIDED | Imported from PRLog.xlsx/CSV with preview (Admin → Import → PR Log). Original PR numbers kept; no approval steps (approved outside the tracker); original row kept in history; unknown people become inactive placeholders, unknown projects/accounts are added inactive, unknown vendors are added unchecked. Re-import skips existing PR numbers; numbering continues after the highest imported number | Owner request, 2026-11-10. Single in-flight PRs on the old Excel form: New request → Start from an Excel PR form |
| 15 | Second drop-down list (Baton Rouge, LED Yr 3, NRL, ONR, RTI) | DECIDED (default) | Not seeded | Looks like an older or other-office list. Admins can add any of it in Reference data |
| 16 | Deltek integration | DECIDED | Accounting system is **Deltek Costpoint** (owner, 2026-11-10). CSV / Excel import of Costpoint exports with preview, matched by Project ID / Account ID, never deletes; CLI for scheduled imports | See docs/runbooks/deltek-import.md. Live connection is OPEN-7 |
| 17 | IT / Security review | DECIDED (default) | Category-driven review step **before** the approvers, not counted toward the 4 | Seeded for IT hardware and Software / SaaS / cloud. Counting it would push big Direct IT buys to 5 steps. See OPEN-8 |
| 18 | Receipt | DECIDED | The **requestor** confirms receipt per line (partial deliveries and returns supported). Admins may record it for them only with a reason | Owner, 2026-11-10 |
| 19 | Order checklist | DECIDED (default) | Vendor from vendor list; SAM.gov exclusion check ≤ 30 days old; PO no.; final amount; payment method; competition record; price-reasonableness note above $10,000; flowdowns confirmed on Direct | Amounts and days editable in Admin → Routing. $10,000 is a placeholder; set it to your purchasing-system threshold |
| 20 | Closeout checklist | DECIDED (default) | All lines received; invoices recorded and paid and equal to final amount; PO attached (invoice/AP orders); invoice or receipt attached; asset tags recorded; no unapproved overrun | Admin can close with exceptions + reason (audited) |
| 21 | Asset tagging | DECIDED (default) | Required per item on accounts flagged asset-tagged (seeded: Accountable Assets, Direct Equipment) | Flag editable per account |
| 22 | Reminders | DECIDED (default) | Approver reminder after 2 business days (then daily); admin escalation after 5 | Sent by the mailer process hourly. Weekends skipped; holidays not |
| 23 | Admin separation of duties | DECIDED (default) | No admin powers on own requests; can't route a step to yourself; can't decide a step you re-routed; buyer can't be the requestor | |
| 24 | COR consent gate | DECIDED | Not built | Owner, 2026-11-10 |
| 25 | Staging on smoke-landing | DECIDED | Cloud Run staging via `.smoke.yml` with `PT_ENV=staging`. Sign-in: **local email + password accounts for testing** (owner, 2026-11-20) with Entra SSO optional alongside; no sign-in method at all fails closed. Random session secret and throwaway SQLite if their secrets are absent; demo data only. Production stays on-prem and Entra-only (local accounts refused at startup) | See docs/runbooks/smoke-landing.md and OPEN-10 |
| 26 | Follow the HR Procurement procedure | DECIDED | The tracker follows the 19-step procedure from HR (owner, 2026-11-30). See the step table at the end of docs/WORKFLOW.md | Replaces the Forms/Power Automate submission, SharePoint PR Tracker and the hand-kept logs; the logs can still be exported as Excel |
| 27 | Who picks approvers | DECIDED | **Requestor picks within the routing rules** (owner, 2026-11-30): routing decides which roles must approve; for group steps the requestor chooses the person; Project/Program Lead stay automatic | Re-approvals after a cost increase go to the whole group |
| 28 | When the PR number is assigned | DECIDED | **By the Procurement Rep after approval** (owner, 2026-11-30), when they accept the request; until then "Request #id". The Rep may type a specific unused number | Imported PRs keep their numbers |
| 29 | Draft PO review | DECIDED | **Procurement Management group** (owner, 2026-11-30): any member except the Rep who prepared the PO; members must be procurement admins. Required when a PO is required | Group created by the migration/seed; add members under Admin → Routing |
| 30 | RFQ and PO thresholds | DECIDED (from the procedure) | RFQ: Direct ≥ $5,000, Indirect ≥ $10,000, unless sole-source/brand-name justified. PO number + review: ≥ $10,000. RFQ and PO numbers are `<FY>-<NNN>` | Editable in Admin → Routing → Procurement procedure. Purchases on an existing agreement/BPA are treated as not needing an RFQ (OPEN-12) |
| 31 | Vendor due diligence | DECIDED (from the procedure) | Required before ordering: SAM Entity Information report, SAM Exclusions report, Size and Socio form attached; SAM registration not expired. W-9 and Vendor Profile form suggested for new vendors, not required | |
| 32 | Notification sender and Procurement mailbox | DECIDED (from the procedure) | Sender `Stellar-Notifications@stephensonstellar.org` (`PT_MAIL_FROM`); approvals complete and receipts go to the shared mailbox set in Admin → Routing (e.g. `pr@stephensonstellar.org`) | |
| 33 | Concurrent changes | DECIDED | Every request-changing route first locks the request's database row (`SELECT … FOR UPDATE`, 15-second timeout), so two people acting at once (two approvers of one group step, a double click) are handled one after the other | Technical review, 2026-12-03. Tested with real concurrent sessions on PostgreSQL (`tests/test_review_fixes.py`) |
| 34 | Test database | DECIDED | Production is PostgreSQL, so CI runs the whole suite and the migrations on it as well as on SQLite. Locally: `PT_TEST_DATABASE_URL=postgresql+psycopg://… pytest` | SQLite alone hid a numeric-overflow crash and ignores row locks |
| 35 | Files that satisfy a checklist | DECIDED | Only a Procurement Rep (not the requestor) may attach vetting documents, RFQ, PO, executed PO and invoice files | Closes a separation-of-duties gap found in the technical review |
| 36 | Logging | DECIDED | Three streams to stdout in UTC: per-request access log with the signed-in user and a request id; every audit event, written after its transaction commits; auth, mail and config messages. `PT_LOG_FORMAT=json` for the SIEM. Never logged: passwords, cookies, CSRF tokens, query strings, bodies | See docs/runbooks/monitoring.md. uvicorn's own access log is off (it has no user) |
| 37 | Health and monitoring signals | DECIDED | `/health` = liveness; `/health/deep` = database + migrations, mail queue age, upload volume (pass/fail only, unauthenticated); Admin > Status shows details; `cli health` for monitors; the mailer container reports queue health | The external monitor points at `/health/deep` |
| 38 | Release gate | DECIDED | A deployment passes only if: PR gate (tests on SQLite and PostgreSQL, contract tests), release gate (secrets, configuration and image scans, container started and verified) and `scripts/verify_deployment.py --require-evidence` against the real URL, including proof that logs reach the SIEM and monitoring sees the service | docs/runbooks/release-pipeline.md. Image HIGH findings warn in PR CI and block in the boundary pipeline |
| 39 | Backups | DECIDED (default) | Nightly `deploy/backup.sh` (database then files, verified, checksummed, 35-day retention, newest 3 always kept) with an off-VM copy; a restore drill after the first backup, after database-changing upgrades and quarterly | RPO = the backup interval (24 h); record the measured RTO in the operations guide. The owner must accept both numbers |
| 40 | Audit history protection | DECIDED | Append-only in the database (triggers, migration 0007): no UPDATE, DELETE or TRUNCATE | Protects against mistakes and casual tampering, not against the table owner's credentials (docs/runbooks/operations.md) |

## Open questions

| # | Question | Default until answered |
|---|---|---|
| OPEN-1 | Do you need one PR to charge several projects or accounts (per-line charging)? | No. One charge per request (row 9) |
| OPEN-2 | Should approved PRs flow to the accounting system? (Owner: nice to have, not required) | No. Use the CSV export |
| OPEN-3 | Virus scanning of uploads (for example ClamAV on the VM) | Not scanned. Files are only ever downloaded, never rendered |
| OPEN-4 | Retention period for requests and files | Keep everything. No automatic deletion |
| OPEN-5 | Delegation while an approver is on leave | Admin reassigns the step. Groups need at least 2 members |
| OPEN-6 | Should this VM go into the ATO repo's inventory and ConMon scope? | Yes, recommended. Add it as an Ubuntu host after first deploy |
| OPEN-7 | Live Costpoint connection: is Costpoint hosted on-prem or in Deltek's cloud (GovCon Cloud)? Can Costpoint's Process Server drop a scheduled export on a file share? | File import only. On-prem: a scheduled export (or a read-only database view) is the simplest automation. Cloud: Costpoint's web-service API, which needs a Deltek-licensed service account |
| OPEN-8 | Should the IT / Security review count toward the 4-approver limit? | No (row 17) |
| OPEN-9 | Holiday calendar for reminder business days | Weekends only |
| OPEN-10 | May staging (commercial Google Cloud, public URL) also offer the GCC High Entra tenant for sign-in, and use a persistent PostgreSQL? | Local test accounts only, throwaway SQLite; demo data only |
| OPEN-11 | Attachments 4 and 6-10 (SAM exclusions report sample, RFQ Log, RFQ template, Summary of Quotes form, PO Log, PO form) were not provided | RFQ Log and PO Log columns are provisional; RFQ and PO documents are attached, not generated. Send the samples to match them exactly and generate the RFQ/PO forms from the request |
| OPEN-12 | Does a purchase on an existing agreement / BPA / GSA schedule at or over the RFQ threshold still need an RFQ? | No RFQ |
