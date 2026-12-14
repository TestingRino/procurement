# Production checklist: handoff

For the person or agent who takes the Procurement Tracker from "built and tested" to "running in production".
Work top to bottom. Tick a box only when its **Evidence** exists. Nothing here is optional unless it says so.

- **Status when this was written:** the application is feature-complete and tested (211+ tests; the whole suite runs
  on SQLite and PostgreSQL 16). It has **never run on the real VM, against the real Entra tenant, or the real mail
  relay**. Section 0 lists what was already done; the rest is what remains.
- **Where things are:** `docs/WORKFLOW.md` (how requests move), `docs/DECISIONS.md` (every decision and open
  question), `docs/runbooks/deploy-onprem.md` (the VM run sheet), `docs/runbooks/operations.md` (day-to-day),
  `docs/runbooks/monitoring.md` (what to watch and alert on), `docs/runbooks/release-pipeline.md` (the deployment
  gate), `docs/TOOLING.md` (every pinned version and known gap).

## Rules (read first; they apply to every item)

1. **No secrets in the repository, logs, tickets or chat. Ever.** Not as examples, not as placeholders that look real.
   Secrets live in the server's secrets folder and the CI secret store. If you find one, stop and report it.
2. **Never weaken a gate to get a green result.** No scanner ignore files, no `nosemgrep`, no loosening of security
   headers, no hook that always succeeds, no skipping a failing test. Fix the cause, or change the rule in a reviewed
   pull request and explain why.
3. **Ask a human before:** any `apply` or deployment to a real environment; anything destructive (`down -v`, `DROP`,
   restores over live data, deleting backups); anything that costs money; anything that changes who can sign in.
4. **Never auto-remediate production.** Detect, report, and let a human approve the change (with a ticket).
5. **Pin everything** (images by digest, packages by hash, CI actions by commit SHA) and record it in `docs/TOOLING.md`.
6. **UTC everywhere.** Commits: `<area>: <what>`, signed, on a branch, merged by pull request after review.
7. **Evidence, not assertions.** Every item below names the command or file that proves it. Keep the outputs (the
   verifier's `evidence.json`, scan reports, restore-drill output) as pipeline artifacts.
8. **Stop and ask** if a command's output differs from what the runbook says to expect.

## 0. Already done (verify, don't redo)

- [x] Application, approval workflow, procurement procedure (19 steps), logs export, imports (Costpoint, PR Log, Excel form).
- [x] Technical review fixed: uploads that satisfy checklists are Procurement-Rep-only; mail can't be stopped by one bad message and survives outages; range checks and fuzzing (0 server errors in 441 hostile requests on PostgreSQL); row locking on every request-changing route; CI on PostgreSQL.
- [x] Audit history is append-only in the database (migration 0007) and is also written to the log after commit.
- [x] Logging: per-request access log with user, client address and request id; JSON format (`PT_LOG_FORMAT=json`); never logs passwords, cookies, query strings or bodies. See `app/observability.py`.
- [x] Health: `/health` (liveness), `/health/deep` (database + migrations, mail queue, upload volume), Admin → Status, `python -m app.cli health`, container health checks. See `app/health.py`.
- [x] Backups: `deploy/backup.sh` and `deploy/restore-drill.sh`, tested against a real PostgreSQL including damaged-file and damaged-backup cases; `python -m app.cli verify-files`.
- [x] Lists paged and eager-loaded (e.g. All requests: 1,036 queries → 42 with the real 415-request log).
- [x] Release gate: `scripts/verify_deployment.py`, the contract tests in `tests/test_production_readiness.py`, and the `release-gate` CI job.
- [x] Runbooks: `docs/runbooks/monitoring.md`, `docs/runbooks/operations.md`, `docs/runbooks/release-pipeline.md`.

## 1. Before anything else: the repository

- [ ] **1.1 The hardening pull request is merged and CI is green**, including the `release-gate` job.
  *Evidence:* the merged PR and a green run of `.github/workflows/ci.yml` on `main`.
- [ ] **1.2 Bump the base image digest** so the image scan is clean at HIGH. Three HIGH advisories (busybox, OpenSSL QUIC) are
  open against the pinned Alpine base; the boundary pipeline fails on them. Needs access to the Alpine mirror.
  Steps: find a newer `python:3.12.x-alpine3.24`, record its digest in `Dockerfile` and `docs/TOOLING.md`, rebuild,
  re-run the image scan. *Evidence:* `trivy image --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 <image>` exits 0.
  Do **not** add an ignore file.
- [ ] **1.3 Mirror `main` into the GitLab inside the boundary** and add the boundary pipeline from
  `docs/runbooks/release-pipeline.md` (stages 3 to 5). Write the two hook scripts (`siem-find-marker.sh`,
  `monitoring-status.sh`) for your SIEM and monitoring product. *Evidence:* a boundary pipeline run that reaches the verify stage.

## 2. Environment (needs IT; an agent can prepare, a human must do)

- [ ] **2.1 The VM** (Ubuntu 24.04, 4 vCPU, 8 GB, 100 GB data disk) built and patched, added to the ATO inventory and
  ConMon scope (OPEN-6 in `docs/DECISIONS.md`). *Evidence:* inventory entry; first patch scan.
- [ ] **2.2 DNS name and TLS certificate** from the internal CA (full chain in the certificate file). Inbound 443 from the
  corporate network only; outbound only to the mail relay and Entra, plus `*.sam.gov` over HTTPS without TLS inspection if SAM.gov checks are automatic (2.5). *Evidence:* `deploy/preflight.sh` passes its certificate and DNS checks.
- [ ] **2.3 Entra ID (GCC High) app registration** with the roles `Procurement.Admin` and `Finance.Admin`, redirect URL
  `https://<name>/auth/callback`, a client secret **with its expiry date in the team calendar**, and users or groups assigned. Until it
  exists: `PT_REQUIRE_ENTRA=false` with local accounts (on-prem run sheet step 6), recorded as an accepted risk.
  *Evidence:* a test sign-in by an admin and by an ordinary user; Admin pages work for the first, return 403 for the second.
- [ ] **2.4 Mail:** a connector or relay that lets this server send as `Stellar-Notifications@stephensonstellar.org`; the shared
  mailbox `pr@stephensonstellar.org` exists. Decide where replies go. *Evidence:* a real test message arrives, with correct SPF/DKIM results.
- [ ] **2.5 Secrets** created on the server only (the three database passwords: bootstrap admin, owner, app; session key of 48+ random characters, Entra client secret,
  SMTP password if used, SAM.gov API key if used), following `deploy/app_secrets.example.sh`. *Evidence:* `deploy/preflight.sh` reports them present without printing them.
- [ ] **2.6 Encrypted backup storage** on a different disk than the data, plus an off-VM copy target. *Evidence:* a test file written and read back.

## 3. Deploy

- [ ] **3.1 Follow `docs/runbooks/deploy-onprem.md`** step by step with a change ticket. Run `deploy/preflight.sh` before `docker compose up`.
- [ ] **3.2 First start:** all containers healthy (`docker compose ps`); Admin → Status shows healthy.
- [ ] **3.3 Configure the application** (Admin → Routing): thresholds, the Procurement shared mailbox, the Procurement
  Management group with **at least two procurement admins**, reminder settings. Import projects and accounts from
  Costpoint (`docs/runbooks/deltek-import.md`), then the PR Log history (Admin → Import). Review the import preview before applying.
- [ ] **3.4 Decide the open questions** in `docs/DECISIONS.md` and record the answers: virus scanning of uploads (OPEN-3),
  retention (OPEN-4), holiday calendar (OPEN-9), RFQ on existing agreements (OPEN-12).
  *Evidence:* the decision rows updated with owner and date.

## 4. Logging and monitoring (the part a pipeline must prove)

- [ ] **4.1 Forward container logs to the SIEM** (JSON, `PT_LOG_FORMAT=json`). Confirm time sync (NTP) on the VM.
- [ ] **4.2 Create the alerts** in `docs/runbooks/monitoring.md` section 3 in your monitoring system, pointing the external
  probe at `/health/deep`.
- [ ] **4.3 Run the verifier in strict mode against the real URL** and keep the report:
  `python scripts/verify_deployment.py --url https://<name> --profile production --require-evidence --log-check-cmd '<your hook>' --monitor-check-cmd '<your hook>' --backup-dir /backup --json evidence.json`.
  *Evidence:* exit code 0 and `evidence.json` showing PASS for `log_pipeline`, `monitoring`, `backups`, `tls_expiry`.
- [ ] **4.4 Fire drills**: run every drill in `docs/runbooks/monitoring.md` section 4 once, record the date and result in the
  table at the end of `docs/runbooks/operations.md`. An alert you have not seen fire is not an alert you have.

## 5. Backups and recovery

- [ ] **5.1 Schedule `deploy/backup.sh`** (nightly) with `RETENTION_DAYS` and an `OFFSITE_CMD` (see `docs/runbooks/operations.md`).
  *Evidence:* two consecutive nightly runs; `LAST_SUCCESS` fresh; the off-VM copy present.
- [ ] **5.2 Restore drill** with `deploy/restore-drill.sh`; write the time it took (your real recovery time) and the amount of
  data you can lose (the backup interval) into `docs/runbooks/operations.md`. Get the owner to accept those numbers.
- [ ] **5.3 Practise a real restore** in the staging environment once, following "A real restore" in the operations guide.

## 6. Security

- [ ] **6.1 Independent security review or penetration test** of the deployed system; fix or formally accept every finding.
- [ ] **6.2 Entra account matching:** sign-in links a pre-created user by `preferred_username`. Replace it with matching on the
  immutable object id, or the verified `email` claim, once the owner decides how admins pre-link people.
- [ ] **6.3 Separate the database roles** if the ATO requires it: a migration/owner role, and a runtime role that does not own
  the tables (so the audit-history trigger can't be disabled by the application's credentials).
- [ ] **6.4 Run the full scan set** on the exact image being deployed (secrets, configuration, image at HIGH and CRITICAL).
  *Evidence:* the reports, attached to the change ticket.

## 7. Acceptance and go-live

- [ ] **7.1 User acceptance test** with real people in each role (requestor, project lead, program lead, Finance, HR/Executive,
  IT/Security, Procurement Rep, Procurement Management). Run one request of each kind end to end: Direct, Indirect, services,
  over the RFQ threshold, over the PO threshold, a returned request, a cost increase above 15%, a receipt in parts.
  *Evidence:* a signed-off test log.
- [ ] **7.2 Rollback plan** written (`docs/runbooks/operations.md`, "Rolling back") and the pre-go-live backup taken and drilled.
- [ ] **7.3 Go-live** under a change ticket; the verifier passes (strict) immediately afterwards; users told how to get help
  (the error page shows a reference; operations asks for it).
- [ ] **7.4 Hypercare:** watch Admin → Status and the alerts daily for two weeks; review the audit events listed in
  `docs/runbooks/monitoring.md` daily.

## 8. After go-live

- [ ] Quarterly: restore drill, fire drills, certificate and Entra-secret expiry check, review of this checklist and `docs/TOOLING.md`.
- [ ] Monthly: update pinned dependencies and the base image (keep the cool-down), re-run all scans.
- [ ] Weekly: the verifier against production (`--require-evidence`) as a scheduled pipeline job.

## Pilot exit: what the pilot relaxes, and the switch that ends it

Relaxed on purpose so the tool can be used before every service is in place. Each is a setting in the server's
`deploy/.env` that only its administrator can change, then `docker compose up -d`. The demo (`docs/demo/`) needs none
of them: it runs on fictional data with no server.

- [ ] **Sign-in without Entra** (`PT_REQUIRE_ENTRA=false`, `PT_LOCAL_AUTH=true`). While on: no multi-factor sign-in,
  and the admin knows each temporary password until its owner changes it. *To end:* finish 2.3, then follow "Moving
  to Entra later" in `docs/runbooks/deploy-onprem.md` step 6. *Evidence:* a sign-in through Entra; the app no
  longer logs "Entra sign-in is not required" at start.
- [ ] **Ordering from an excluded or expired vendor** (`PT_PILOT_ORDER_OVERRIDE`, on unless set). While on: a buyer
  can order from a vendor marked excluded in SAM.gov or with an expired registration, giving a reason (FAR 9.405:
  settle any exclusion with the contracts lead first). *To end:* set `PT_PILOT_ORDER_OVERRIDE=false`; those vendors
  then can't be ordered from, and Flag and Review results keep the reasoned override. Review the overrides used
  (each request's history, and `ordered_despite_sam` in the application log) and decide with the procurement owner
  whether Flag and Review should keep it. *Evidence:* an order to an excluded vendor refused with the reason given.

## Known gaps and decisions still open

| Item | Where | Default until decided |
|---|---|---|
| RFQ Log, PO Log, RFQ and PO document templates not provided | `docs/DECISIONS.md` OPEN-11 | Log columns are provisional; RFQ and PO documents are attached, not generated |
| Virus scanning of uploads | OPEN-3 | Files are download-only (images shown only when verified by content) and are not scanned |
| Retention of requests and files | OPEN-4 | Keep everything; no automatic deletion |
| Live Costpoint connection | OPEN-7 | File import only |
| Holiday calendar for reminders | OPEN-9 | Weekends only |
| SAM.gov API key (a user with a role in the company's SAM.gov registration) | `docs/runbooks/deploy-onprem.md` step 0 | No key: vendors are checked in SAM.gov by hand; the vendor page says automatic checks are off |
| Base image HIGH advisories | `docs/TOOLING.md` | Not exploitable here (no busybox HTTP daemon, no QUIC); must be fixed before the boundary pipeline passes |

## Definition of done

Production is ready when **every box above is ticked with its evidence**, the verifier passes in strict mode against the
real URL, one restore drill and one set of fire drills are recorded, and the owner has signed the go-live ticket.
