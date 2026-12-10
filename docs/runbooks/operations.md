# Operations guide

For the person running the Procurement Tracker day to day. Commands run on the VM, in the deploy folder
(where `compose.yml` is), as the `deploy` user. Anything that says **stop** means: do not continue, ask the
developer or the change owner.

Shorthand used below: `dc` means `docker compose`.

## What runs

| Container | Job | Health |
|---|---|---|
| `db` | PostgreSQL 16 (data in the `pgdata` volume) | `pg_isready` |
| `app` | The web app (uploads in the `uploads` volume). Runs database migrations when it starts | image health check on `/healthz` |
| `mailer` | Sends queued email every 30 s and approval reminders hourly; with a SAM.gov API key, re-checks vendors that are due | `python -m app.cli health --only database,mail` |
| `proxy` | nginx: TLS on port 443, the only published port | checked from outside by `scripts/verify_deployment.py` |

Where to look first: **Admin → Status** in the app, then `dc ps`, then `dc logs --since 30m <container>`.
What the alerts mean: [monitoring.md](monitoring.md).

## Everyday tasks

| Task | How |
|---|---|
| Is everything healthy? | `dc ps` (all "healthy"), and Admin → Status |
| Read recent logs | `dc logs --since 30m app` (also `mailer`, `db`, `proxy`). Find one user's error by its reference: `dc logs app \| grep <reference>` |
| Restart one service | `dc restart app` (about 10 seconds of downtime; nothing is lost) |
| Restart everything | `dc down && dc up -d` (never `dc down -v`: **that deletes the data volumes**) |
| Add a Procurement Management member | They must be a procurement admin (the `Procurement.Admin` role in Entra); then add them under Admin → Routing → Groups. The group needs at least two, because the Rep who prepared a PO can't review it |
| Make someone an admin | In Entra ID: assign the `Procurement.Admin` or `Finance.Admin` app role. It takes effect at their next sign-in |
| See what was sent | Admin → Email |
| Check files against their checksums | `dc exec app python -m app.cli verify-files` (add `--quick` for existence and size only) |
| Check a vendor in SAM.gov now | Admin → Vendors → **Check SAM.gov**, or `dc exec app python -m app.cli sam-check --vendor <id>` (`--due` for every vendor due a check). Exit code 1 means a result needs a look |

## Backups

`deploy/backup.sh` backs up the database and the uploaded files together, verifies them, writes checksums and
removes old backups. Run it nightly:

```bash
sudo tee /etc/cron.d/procurement-backup <<'EOF'
30 1 * * * deploy BACKUP_DIR=/backup RETENTION_DAYS=35 OFFSITE_CMD='rsync -a "$1" backup@vault.example.internal:/srv/procurement/' /opt/procurement/deploy/backup.sh >> /var/log/procurement-backup.log 2>&1
EOF
```

(Adjust the paths and the `OFFSITE_CMD` to your environment. Keep `BACKUP_DIR` on a different, encrypted disk.)
Success is recorded in `/backup/LAST_SUCCESS`; failure in `/backup/LAST_FAILURE`. Monitoring alerts when the first is older than 26 hours.

### Restore drill (prove the backups work)

```bash
deploy/restore-drill.sh            # the newest backup
deploy/restore-drill.sh procurement-20261203T0130Z
```

It restores into a scratch database, never the live one, compares the row counts and migration version with what the
backup recorded, and checks every uploaded file against its checksum. Run it after the first backup, after any upgrade
that changes the database, and every quarter. Add the result to the log at the end of this page.

### A real restore (disaster)

1. **Stop** and confirm with the change owner. Note the time and the reason.
2. Stop the app: `dc stop app mailer proxy`.
3. If the live database still exists and might be needed for investigation, copy it first (`backup.sh` into another folder).
4. Recreate the database and load the backup:
   ```bash
   dc exec -T db psql -U pt_admin -d postgres -c "DROP DATABASE procurement" -c "CREATE DATABASE procurement OWNER pt_owner" -c "REVOKE ALL ON DATABASE procurement FROM PUBLIC" -c "GRANT CONNECT ON DATABASE procurement TO pt_app"
   dc exec -T db pg_restore -U pt_owner -d procurement --no-owner --exit-on-error < /backup/procurement-<time>/db.dump
   ```
5. Restore the files into the uploads volume:
   ```bash
   dc run --rm --no-deps -T -v /backup/procurement-<time>:/in:ro --entrypoint tar app -xzf /in/uploads.tar.gz -C /data/uploads
   ```
6. `dc up -d`, then `dc exec app python -m app.cli verify-files` (must report 0 problems) and Admin → Status (must be healthy).
7. Run `scripts/verify_deployment.py` (see [release-pipeline.md](release-pipeline.md)). Anything done between the backup and the failure is lost; tell the people affected.

## Upgrading

1. Read the release notes and the migration list (`migrations/versions/`). **Stop** if a migration drops or rewrites data without a plan.
2. Take a backup (`deploy/backup.sh`) and run the restore drill on it.
3. Build or pull the new image; set `PT_VERSION` in the deploy folder's `.env` to the new tag.
4. `dc up -d`. The app container migrates the database when it starts. Watch `dc logs -f app` until it is serving.
5. `scripts/verify_deployment.py` must pass (strict mode in production). Then sign in and open one request.

### Rolling back

- **No database migration in the release:** set `PT_VERSION` back to the old tag and `dc up -d`.
- **The release added a migration:** most migrations only add columns or tables, so the old version keeps working
  against the new schema. If it does not, restore the pre-upgrade backup (a real restore, above). Do not run
  `alembic downgrade` on production data unless the developer has said that migration is safe to reverse.

## Rotating secrets

| Secret | Where | Effect and steps |
|---|---|---|
| Session signing key (`PT_SESSION_SECRET`) | the server's secrets file | Everyone is signed out. Replace with a new random value of 48+ characters, `dc restart app` |
| Database password | `db_password` (the `pt_app` role), `db_owner_password` (`pt_owner`), `db_admin_password` (`pt_admin`) | Change the role password in PostgreSQL (`dc exec db psql -U pt_admin -d procurement -c "ALTER ROLE pt_app PASSWORD '...'"`), update the secret file, `dc up -d app mailer` (or `dc run --rm migrate` for the owner) |
| Entra client secret (`PT_OIDC_CLIENT_SECRET`) | Entra app registration and the server's secrets file | Entra secrets expire (6–24 months). Create the new one first, update the secrets file, `dc restart app`, then delete the old. **Put the expiry date in your calendar** |
| SMTP credentials | secrets file, if your relay needs a login | Update, `dc restart mailer` |
| SAM.gov API key (`PT_SAM_API_KEY`) | SAM.gov Account Details and the server's secrets file | Generate the new key in SAM.gov (the old one stops working), update the secrets file, `dc up -d app mailer`, then **Check SAM.gov** on one vendor. Find out from SAM.gov whether the key expires and put the date in your calendar |
| TLS certificate | the server's tls folder | Replace the certificate and key, `dc restart proxy`, run the verifier (it reports days left) |

Never paste a secret into a ticket, chat or the repository. If one is exposed, rotate it immediately.

## The mail relay is down

Symptoms: the `mail` check in Admin → Status fails; Admin → Email shows "waiting to send". **Nothing is lost**: the
mailer keeps trying every 30 seconds, and messages go out when the relay returns. Check, in order:
`dc logs --since 30m mailer`; the relay's status; the firewall rule to the relay; the credentials. After the fix, the queue
drains by itself. Messages that failed permanently (a refused recipient, for example) stay in Admin → Email marked "failed"
with the reason.

## Common problems

| Symptom | Likely cause | What to do |
|---|---|---|
| Nobody can sign in | Entra secret expired, wrong redirect URL, or `PT_BASE_URL` wrong | Check `dc logs app` and Entra sign-in logs; rotate the secret; confirm `PT_BASE_URL` |
| A user says "approval needed" email never arrived | Mail queue stuck, or the address is wrong | Admin → Email; Status page; check the user's address on Admin → Users |
| Error page with a reference | A bug or a bad input | `dc logs app \| grep <reference>` gives the exact request and the traceback; send both to the developer |
| "Someone else is changing this request" | Two people acted at the same moment | Wait a few seconds and try again |
| Uploads fail | The upload volume is full | `df -h`; free space; the `uploads` check tells you |
| SAM.gov checks show "lookup failed" | The key is wrong or expired, SAM.gov is down, the firewall blocks `api.sam.gov`, or TLS inspection | Vendor History shows the HTTP status. `dc logs --since 1h mailer`. The daily run stops at the first failure and tries again in an hour; until it works, check vendors by hand |
| Status shows `database` failing after an upgrade | The new image did not migrate | `dc logs app`; `dc restart app` |

## Protecting the audit history

The audit table is append-only: the database refuses updates, deletes and truncation (migration 0007). The one legitimate
reason to change it is a legally required purge under the retention policy. That is a **change-ticket and owner-approval
event**: take a backup, record the ticket number, then as the database owner
(`dc exec db psql -U pt_owner -d procurement`) run
`ALTER TABLE audit_events DISABLE TRIGGER audit_events_no_change;`, make the change, and immediately
`ALTER TABLE audit_events ENABLE TRIGGER audit_events_no_change;`. The app and mailer connect as `pt_app`, which owns
nothing and has only read and insert rights on `audit_events` (migration 0008), so a compromised app cannot do this.
Only the owner and bootstrap logins can; keep `db_owner_password` and `db_admin_password` off the app host's shared
locations and out of tickets.

**Existing database from before the role split** (it ran as a single `procurement` login): once, as that login, create
the roles as in `deploy/db-init/10-roles.sh`, then `REASSIGN OWNED BY procurement TO pt_owner;`, switch `compose.yml`
and the secret files to the new layout, and run `docker compose up -d` so `migrate` grants `pt_app` its rights.

## Logs of what was done

Keep a short record here (or in your ticket system) of each of these.

| Date (UTC) | What | Result | By |
|---|---|---|---|
| | First restore drill | | |
| | Fire drill: service down | | |
| | Fire drill: mail stuck | | |
| | Fire drill: privileged change reaches the SIEM | | |
| | Certificate renewed | | |
| | Entra client secret rotated (next expiry: ) | | |
