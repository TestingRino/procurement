# Monitoring and logging: what must be in place, and how it is proven

This page says what to watch, what to alert on, and how the pipeline proves it works. The code produces
the signals; **your** log store and monitoring system consume them. Whether those two systems really
receive the signals can only be proven in your environment, which is what
`scripts/verify_deployment.py` does (see [release-pipeline.md](release-pipeline.md)).

Three layers, from cheapest to strongest:

| Layer | Question it answers | Where it is proven |
|---|---|---|
| **Contract** | Does the code produce the right signals? | Automated tests on every change (`tests/test_observability.py`, `tests/test_health.py`, `tests/test_production_readiness.py`) |
| **Deployment** | Is the running system healthy and configured safely? | `scripts/verify_deployment.py` after every deployment |
| **Evidence** | Do the logs reach the SIEM, does monitoring see the service, do alerts fire? | The `--log-check-cmd` and `--monitor-check-cmd` hooks, plus the quarterly fire drills below |

## 1. Health signals

| Signal | Use | Healthy |
|---|---|---|
| `GET /health` (also `/healthz`) | Liveness: the web process answers. Load balancers and the container health check | HTTP 200 `{"status":"ok"}` |
| `GET /health/deep` | Readiness: the app can do its job. **Point the external monitor here.** Unauthenticated; returns only pass/fail per check, never details | HTTP 200, `{"status":"ok", ...}`. HTTP 503 = degraded |
| Admin → Status | The same checks with the details an administrator needs | Everything "ok" |
| `python -m app.cli health` | The same checks for cron jobs and container health checks. Exit code 0 / 1 | exit 0 |
| `docker compose ps` | Container health. `db`, `app` and `mailer` all report it | all "healthy" |

### What each deep check means

- **`database`**: the database answers a query and its migration version matches the code. *Failing:* the
  database container is down or unreachable, or the app was upgraded without running migrations (the app
  container runs `alembic upgrade head` on start). *Do:* `docker compose ps`, `docker compose logs db app`.
- **`mail`**: queued email is leaving. Fails when the oldest waiting message is older than
  `PT_HEALTH_MAIL_MAX_AGE_MINUTES` (default 15). Messages that failed permanently are a **warning**, not an outage.
  *Failing:* the mail sender stopped, or the mail server is unreachable. Nothing is lost: messages stay queued and
  are retried every 30 seconds. *Do:* `docker compose logs mailer`; check the relay; see
  [operations.md](operations.md#the-mail-relay-is-down).
- **`uploads`**: the upload volume is writable and has free space (at least 500 MB and 5% by default). *Failing:*
  the volume is full or read-only. *Do:* free space or grow the disk; uploads fail until then.

## 2. Log streams

Everything goes to standard output (the container log driver forwards it) in **UTC**. Set
`PT_LOG_FORMAT=json` (the production example does) for one JSON object per line.

| Logger | What it records | Key fields |
|---|---|---|
| `procurement.access` | One line per request: **who did what, from where**. INFO for success, WARNING for 4xx, ERROR for 5xx (with the traceback). Health probes and static files are DEBUG only | `method`, `path`, `status`, `ms`, `user` (user id or null), `ip`, `rid` |
| `procurement.audit` | Every audit-history event, written **after its transaction commits** (a rolled-back action never appears) | `action`, `actor` (email), `request` (request id), `summary` |
| `procurement.auth` | Failed sign-ins (`failed sign-in for '<address>' from <ip>: <reason>`) and refused disabled accounts. Never the password | message |
| `procurement.mail` | Mail failures and outages: `mail to <address> failed`, `mail server unavailable` | message |
| `procurement.workflow` | Mail that could not be queued (invalid address) | message |
| `procurement.config` | Startup configuration warnings (no sign-in method, missing base URL) | message |

Each response carries an `X-Request-ID` header, and the same id (`rid`) is in the access log. When a user reports an error,
ask for the id on the error page or in their browser's network tab and search the log for it.

**Never logged:** passwords, session cookies, CSRF tokens, query strings, request bodies, uploaded file contents.
Tests enforce this (`tests/test_observability.py`).

The database also keeps the audit history (Admin → request → History, and the audit-file ZIP). It is append-only at
the database level (migration 0007). The log copy lets the SIEM alert without database access.

### Audit actions worth alerting on

| Action (`procurement.audit` `action=`) | Why it matters | Suggested response |
|---|---|---|
| `login` | Every successful sign-in | Baseline; look for sign-ins from unexpected networks or hours |
| `login_locked` | An account locked after repeated wrong passwords (local accounts, testing only) | Review the source address |
| `password_set` | An admin set a local password | Confirm it was requested |
| `admin_edit`, `step_reassigned`, `step_skipped`, `step_removed`, `step_added` | An administrator changed a request or re-routed approvals | Daily review; check the recorded reason |
| `threshold_changed`, `routing_changed`, `notifications_changed`, `procedure_changed`, `group_saved`, `user_saved`, `user_created`, `delegation_set` | Approval rules, groups, people or settings changed | **Alert** and review the same day |
| `closed_with_exceptions` | A request was closed with checklist items open | Weekly review |
| `file_removed` | A file was soft-deleted (it is kept) | Weekly review |
| `audit_file_exported`, `exported`, `pr_log_imported`, `reference_imported` | Data left the system or was bulk-loaded | Daily review |
| `escalated` | An approval waited past the escalation limit | Informational; Procurement follows up |

## 3. Alerts to create

Create these in your monitoring system. Severity is a suggestion; set it to your on-call policy.

| Alert | Condition | Source | Severity | First action |
|---|---|---|---|---|
| Service down | `/health/deep` not HTTP 200 for 3 consecutive minutes | external probe | Page | Admin → Status, `docker compose ps` |
| Mail stuck | `mail` check failing | `/health/deep` or the `mailer` container turning unhealthy | Ticket within 1 h | [operations.md](operations.md#the-mail-relay-is-down) |
| Disk filling | `uploads` check failing, or host disk above 85% | `/health/deep`, host monitoring | Ticket; page above 95% | Free space, grow the disk |
| Backup missing | `LAST_SUCCESS` in the backup folder older than 26 hours, or `LAST_FAILURE` newer than it | host monitoring or `verify_deployment.py --backup-dir` | Ticket | `deploy/backup.sh` by hand, read its error |
| Certificate expiring | TLS certificate valid for fewer than 30 days (page under 7) | external probe | Ticket | Renew, replace `deploy/tls/server.crt`, restart the proxy |
| Server errors | any `procurement.access` line with `status` ≥ 500 | SIEM | Ticket; page on a burst | Search the log for the `rid`, read the traceback |
| Sign-in attack | 5 or more `failed sign-in` from one address in 10 minutes | SIEM | Ticket | Block or investigate the source |
| Admin probing | repeated 403 on `/admin` paths for one `user` | SIEM | Ticket | Review the account |
| Privileged change | any audit action in the "alert" rows above | SIEM | Ticket, same day | Compare with the change record |
| Container restarts | a container restarted more than twice in an hour | host monitoring | Ticket | `docker compose logs` |
| Silence | no `procurement.access` lines for 15 minutes during working hours | SIEM | Ticket | The app or the log forwarder is down |
| Clock drift | host time differs from NTP | host monitoring | Ticket | Fix NTP: every timestamp depends on it |

## 4. How the pipeline proves it

`scripts/verify_deployment.py` (details in [release-pipeline.md](release-pipeline.md)):

1. sends a request for `/_probe/<unique marker>`, which the access log records;
2. runs **your** `--log-check-cmd` until that marker appears **in your log store**. That proves the whole path
   from the application to the container log to your forwarder to the SIEM. If the command can't find it,
   the pipeline fails;
3. runs **your** `--monitor-check-cmd`, which must succeed only when the monitoring system reports the
   service up and being checked;
4. with `--require-evidence`, a missing hook is a failure.

### Fire drills (quarterly, and after any change to logging or monitoring)

An alert you have never seen fire is an alert you don't have. Record the date and result of each drill.

| Drill | How | Expected |
|---|---|---|
| Service down | `docker compose stop app` for 5 minutes | "Service down" fires; recovers after `start` |
| Mail stuck | `docker compose stop mailer`, submit a test request, wait 20 minutes | "Mail stuck" fires; mail arrives after `start` |
| Failed sign-ins | Five wrong sign-ins (testing environment) | "Sign-in attack" fires; the lines are in the SIEM with the right address |
| Privileged change | Change a notification setting on the Routing page | The `notifications_changed` event reaches the SIEM and alerts |
| Backup failure | Run `deploy/backup.sh` with a wrong `BACKUP_DIR`, check `LAST_FAILURE` | "Backup missing" fires |
| Log silence | Stop the log forwarder for 20 minutes | "Silence" fires |

## 5. What this supports in the ATO

These controls support (they do not by themselves satisfy) NIST SP 800-53 Rev 5 families: AU-2/AU-3/AU-12 (events
logged with who, what, when, where), AU-8 (UTC time stamps), AU-9 (append-only audit history), AU-6 and SI-4
(alerts and review), and CP-9 (backups, restore drills). Keep the JSON evidence file from every deployment as an
assessment artifact.
