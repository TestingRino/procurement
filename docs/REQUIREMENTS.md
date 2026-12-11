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

## SAM.gov vendor register (REQ-020 to REQ-039)

| ID | Requirement | Tests |
|---|---|---|
