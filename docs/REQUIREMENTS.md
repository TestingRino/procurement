# Requirements

Requirements added from 2026-12-10 onward. Each has tests named `test_REQ_###_<description>`; earlier behaviour is described in `docs/WORKFLOW.md` and `docs/DECISIONS.md` and covered by the existing tests.

ID ranges are reserved per piece of work so branches can add rows without colliding.

## Security fixes (REQ-001 to REQ-019)

| ID | Requirement | Tests |
|---|---|---|
| REQ-001 | A request is never approved without an independent approver: a step whose approver is the requestor becomes unassigned for an admin to reassign, never skipped. | `test_REQ_001_single_person_routing_cannot_auto_approve`, `test_REQ_001_unassigned_self_step_can_be_reassigned_to_another_approver`, `test_REQ_001_duplicate_skip_is_backed_by_a_real_approval` |
| REQ-002 | An uploaded Excel PR form or PR Log is refused before parsing when it is over the upload limit or unpacks past a cap; a form with too many or too large pictures is refused; the form import runs off the event loop. | `test_REQ_002_*` in `tests/test_history_import.py` |
| REQ-003 | An admin cannot grant themselves approval authority: delegate another approver's steps to themselves, raise their own approval limit, join an approval group, or name themselves on a routing rule. Another admin must make the change (`app/authority.py`). | `test_REQ_003_*` in `tests/test_authority.py` |
| REQ-004 | The admin who placed an order cannot also record its receipt on the requestor's behalf or mark its invoice paid; another admin must (the orderer is read from the `status_changed` audit event, `app/purchasing/common.py`). | `test_REQ_004_*` in `tests/test_authority.py` |
| REQ-005 | An admin cannot gain approval steps through any configuration path: a routing rule naming them or a group they belong to, the threshold, PO review or category review group (checked on every save), reactivating a group they are in, or a project/program lead assignment. | `test_REQ_005_*` in `tests/test_authority.py` |
| REQ-006 | An admin cannot grant approval authority (delegation, group, routing rule, lead, limit, admin role) to a local account whose password they have ever set or reset (read from the audit trail by account id, so a later password or email change does not lift it). | `test_REQ_006_*` in `tests/test_authority.py` |
| REQ-007 | The app and mailer connect to PostgreSQL as a data-only role that owns nothing and can only read and insert `audit_events` and only read `alembic_version` (for the deep health check); migrations run as a separate owner role in a one-shot `migrate` service that is the only holder of the owner password (`deploy/compose.yml`, `deploy/db-init/10-roles.sh`, migration 0008, no-op on SQLite). | `test_REQ_007_*` in `tests/test_db_roles.py` |
| REQ-009 | Entra sign-in accepts only tokens whose `tid` is the tenant in `PT_OIDC_AUTHORITY` (none if the authority names no tenant); a pre-created account is linked by email once, with an audit event; a later sign-in cannot change an account to an email another account has. | `test_REQ_009_*` in `tests/test_entra_signin.py` |
| REQ-010 | The restore drill's file check connects to the restored database as the app role with the app role's password, and runs as the user who unpacked the backup, so it can read the private scratch folder (`deploy/restore-drill.sh`). | `test_REQ_010_*` in `tests/test_backup_tools.py` |
| REQ-011 | The proxy looks the app up through Docker's DNS on each use, so a restarted or recreated app container is reachable without restarting the proxy (`deploy/nginx.conf`). | `test_REQ_011_*` in `tests/test_production_readiness.py` |
| REQ-012 | The deployment verifier's certificate check trusts the internal CA given with `--cafile`, like its other requests (`scripts/verify_deployment.py`). | `test_REQ_012_*` in `tests/test_verify_deployment.py` |
| REQ-013 | The mailer's Docker health check loads the same secrets file and app-role database URL as the mailer, so it reports the mailer's real state (`deploy/compose.yml`). | `test_REQ_013_*` in `tests/test_production_readiness.py` |
| REQ-014 | The database reports healthy only once it accepts network connections, so `migrate` never starts against the temporary server the first-start init scripts run on (`deploy/compose.yml`). | `test_REQ_014_*` in `tests/test_production_readiness.py` |
| REQ-015 | Business dates (order, receipt and payment dates, need-by checks, SAM.gov expiry, fiscal years, business days) are dates in `PT_TIMEZONE`, not UTC; timestamps stay UTC. Staging and production refuse to start without a valid zone; on-prem, Cloud Run staging and CI set `America/Chicago` (`app/workflow.py`, `app/config.py`). | `test_REQ_015_*` in `tests/test_workflow.py`, `tests/test_staging.py`, `tests/test_production_readiness.py` |

## SAM.gov vendor register (REQ-020 to REQ-039)

| ID | Requirement | Tests |
|---|---|---|
| REQ-020 | Look a vendor up in SAM.gov by UEI, else CAGE, else name (entity and exclusions), and fetch its FAR/DFARS reps-and-certs PDF. The API key is sent only to https URLs on sam.gov and dropped on a redirect away from it | `tests/test_sam_client.py` |
| REQ-021 | Assess a lookup as Clear, Review or Flag, with a reason for each finding: registration status and expiry (warning window), exclusions, reps and certs, assistance-only registration, several or no matches, listed IDs that differ from SAM.gov | `tests/test_sam_rules.py` |
| REQ-022 | Each check is recorded: result, reasons, who ran it, live or demo, the SAM.gov record, and the evidence files (entity and exclusions responses, reps-and-certs PDF) with size and SHA-256. An audit event is written. The API key is never saved | `tests/test_sam_register.py` |
| REQ-023 | A check updates the vendor: last-checked date only when both lookups worked; registration expiry and exclusion mark from SAM.gov (a name-only match leaves the mark alone); UEI and CAGE only when blank (a listed value that differs gets Review). Changing what the vendor is looked up by (UEI, CAGE, or the name of a vendor with neither) clears its result, reasons and check date | `tests/test_sam_register.py`, `tests/test_sam_pages.py` |
| REQ-024 | A request cannot be marked Ordered while the vendor is marked excluded, its registration has expired, or its latest result is Flag or Review, unless the buyer ticks the override and gives a reason (pilot); the override is audited. Every other order check still blocks | `tests/test_sam_order_gate.py` |
| REQ-025 | Admins see each vendor's latest result and reasons, filter by Flag, Review, due or expiring, run a check now, see every past check with its evidence files, and edit the expiry warning, re-check age and daily check limit (audited). Requestors cannot see the register | `tests/test_sam_pages.py` |
| REQ-026 | The mail worker re-checks due vendors (never checked, or last checked at least the re-check age ago) within the daily check limit, counting manual checks, and stops at the first failed lookup; on-prem, the mailer container shares the uploads volume so the evidence it saves is where the app reads it (`deploy/compose.yml`). `sam-check --vendor ID \| --due` runs checks from the command line | `tests/test_sam_register.py` |
| REQ-027 | The logs export has a Vendor register sheet. The file check (`verify-files`) covers check evidence | `tests/test_sam_pages.py` |
| REQ-028 | Checks run against SAM.gov with `PT_SAM_API_KEY`, or against fictional data with `PT_SAM_DEMO` (refused in production). With neither, a check says why it cannot run and the vendor page says checks are off. The example vendors from `demo-data` are in the fictional records | `tests/test_sam_register.py`, `tests/test_sam_pages.py` |
| REQ-029 | `PT_PILOT_ORDER_OVERRIDE` (on unless set) decides whether REQ-024's override also covers a vendor marked excluded or with an expired registration. Set false at pilot exit: those always block ordering, with or without a reason, and Flag and Review keep the override; the request page says which can be overridden. | `test_REQ_029_*` in `tests/test_sam_order_gate.py` |

## On-prem sign-in without Entra (REQ-040 to REQ-049)

| ID | Requirement | Tests |
|---|---|---|
| REQ-040 | Production signs in with Entra only, unless the server's settings (`deploy/.env`) say `PT_REQUIRE_ENTRA=false` (operator, 2026-12-14). Then it signs in with local accounts only: it needs `PT_LOCAL_AUTH=true`, refuses to start if the Entra settings are also set (never both, or an admin could give an Entra user's account a local password and sign in as them without Entra's multi-factor sign-in), and logs a warning at every start. Nothing in the app changes the setting, and it relaxes no other production rule. | `test_REQ_040_*` in `tests/test_local_auth.py` |
| REQ-041 | `deploy/preflight.sh` applies the same rule: with `PT_REQUIRE_ENTRA=false` it checks `PT_LOCAL_AUTH`, `PT_LOCAL_ADMIN_EMAIL` and the `PT_LOCAL_ADMIN_PASSWORD` secret instead of the Entra settings, fails if `PT_OIDC_CLIENT_ID` is filled in, and warns; otherwise it requires the Entra settings as before. | `test_REQ_041_*` in `tests/test_production_readiness.py` |

## Demo kit (REQ-050 to REQ-059)

| ID | Requirement | Tests |
|---|---|---|
| REQ-050 | `docs/demo/env.example` runs the whole demo with `docker run --env-file`, unchanged: development rules, example people and requests, fictional SAM.gov data, email to the log, the mail sender in the container, no secrets. The sample files in `docs/demo/samples/` import as `docs/demo/README.md` describes, on top of the demo data. | `test_REQ_050_*` in `tests/test_demo_kit.py` |
| REQ-051 | On SQLite (development, the demo, staging) pages keep reading while another process writes: the database runs in WAL mode (`app/db.py`). | `test_REQ_051_*` in `tests/test_demo_kit.py` |
| REQ-052 | `deploy/env.example` and `deploy/app_secrets.example.sh` together list every `PT_` setting except the four `compose.yml` and the image set. | `test_REQ_052_*` in `tests/test_demo_kit.py` |
