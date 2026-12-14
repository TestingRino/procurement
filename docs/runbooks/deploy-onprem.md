# Run sheet: first deployment on vSphere

Who runs this: a system administrator with vCenter, Entra ID (GCC High) admin, internal CA and
DNS access. Expect about half a day. Before each numbered step, read what it does. If a step's
output differs from "Expect", stop and paste the output back to the developer.

Nothing in this run sheet spends cloud money. Step 2 creates a VM, so file a change ticket first.

**Already verified (2026-11-10, in a test environment):** the image builds; the full stack
(PostgreSQL, app, mailer, nginx/TLS) starts in production mode; migrations run on start; HTTPS
serves the app with its security headers; the step 8 seed command and the step 11 backup command
work; `deploy/preflight.sh` catches a wrong certificate, DNS, sign-in and SMTP setup. **Not yet
verified:** real Entra sign-in and real email — those need your tenant and relay (step 10).

## 0. Collect these first

Fill this in before you start. None of it is secret, so it can go in the change ticket.

| Item | Example | Used in |
|---|---|---|
| Hostname | `procurement.<internal domain>` | 1 (redirect URI), 4, 6 |
| VM IP address | from your IPAM | 2, 4 |
| Entra tenant ID | GUID from Entra overview | 6 |
| Who gets `Procurement.Admin` / `Finance.Admin` | names | 1.5 |
| Security group of requestors | about 70 people | 1.5 |
| SMTP relay host and port; does it need a login? | `smtp.<domain>:587` | 6 |
| From address for notifications | `procurement-tracker@<domain>` | 6 |
| How to request a server certificate from the internal CA | ticket queue / contact | 4 |
| Internal Git mirror URL of this repo | GitLab inside the boundary | 5 |
| Corporate TLS-inspection CA bundle, if outbound HTTPS is inspected | `.pem` file | 5 |
| Change ticket number | `CHG-####` | 2 |
| SAM.gov API key (optional, for automatic vendor checks) | from a user with a role in the company's SAM.gov registration: SAM.gov → Account Details → Public API Key (1,000 requests a day) | 6 |
| Outbound HTTPS from the VM to `api.sam.gov` and `sam.gov`, not TLS-inspected (only with an API key) | firewall / proxy request | 6 |

## 1. Register the app in Entra ID (GCC High)

Without Entra for now: skip this step and follow "Signing in without Entra" in step 6.

1. Go to Entra admin center (`entra.microsoft.us`) → App registrations → New registration.
   - Name: `Procurement Tracker`. Supported account types: this organizational directory only.
   - Redirect URI (Web): `https://<hostname>/auth/callback`, using the hostname you choose in step 4.
2. Under **App roles**, create two roles, each with allowed member type Users/Groups:
   - Value `Procurement.Admin`, display name "Procurement admin"
   - Value `Finance.Admin`, display name "Finance admin"
3. Under **Token configuration**, make sure the ID token includes `email` and
   `preferred_username` (optional claims).
4. Under **Certificates & secrets**, create a client secret with a 12-month expiry. Copy the
   value now, because it is shown only once. Add a calendar reminder to rotate it.
5. Go to Enterprise applications → Procurement Tracker:
   - Properties: set **Assignment required = Yes**, so only assigned people can sign in.
   - Users and groups: assign the requestor population (a security group of about 70 people)
     with the default role. Assign Procurement staff to `Procurement.Admin` and Finance staff to
     `Finance.Admin`.
6. Record the **Tenant ID** and the **Application (client) ID**. They are not secrets.

Expect: the app has two app roles and at least one admin assigned to each.

## 2. Create the VM

- Ubuntu 24.04 LTS, built from your hardened golden image if one is ready (ATO repo, Phase 4).
- 2 vCPU, 4 GB RAM, 40 GB OS disk plus a 100 GB data disk mounted at `/var/lib/docker`.
- Inbound access: TCP 443 from the corporate network only. Outbound access: the SMTP relay,
  `login.microsoftonline.us` (sign-in), and Docker Hub or your registry mirror during install.
- Install Docker Engine and the compose plugin from Docker's apt repository.
- Create a `deploy` account in the `docker` group.

Expect: `docker compose version` prints v2.x.

## 3. PostgreSQL image (already pinned)

`deploy/env.example` already contains the verified value
`postgres:16.10-bookworm@sha256:38471f33…` (checked 2026-11-10; full digest in
`docs/TOOLING.md`). Nothing to do unless you are upgrading PostgreSQL. To re-check it from a
machine that can reach Docker Hub:

```bash
docker buildx imagetools inspect postgres:16.10-bookworm --format '{{json .Manifest.Digest}}'
```

Expect the same digest as in `env.example`. If it differs, stop and ask the developer.

## 4. DNS and TLS certificate

1. Create a DNS record, for example `procurement.<internal domain>`, pointing at the VM.
2. Request a server certificate for that name from the internal CA.
3. Place the certificate files on the VM:
   - `/opt/procurement/deploy/tls/server.crt`: the certificate plus the CA chain
   - `/opt/procurement/deploy/tls/server.key`: the private key, with mode 600

## 5. Get the code and build the image

```bash
sudo mkdir -p /opt/procurement && sudo chown deploy: /opt/procurement
```

```bash
git clone <internal GitLab mirror URL of this repo> /opt/procurement && cd /opt/procurement
```

```bash
docker build -t procurement-tracker:$(git rev-parse --short HEAD) .
```

If your network inspects outbound HTTPS, `pip` fails with `CERTIFICATE_VERIFY_FAILED`. Pass the
corporate CA bundle as a build secret instead (it is not stored in the image):

```bash
docker build --secret id=extra_ca,src=/path/to/corporate-ca.pem -t procurement-tracker:$(git rev-parse --short HEAD) .
```

Expect: the build finishes with `naming to docker.io/library/procurement-tracker:<commit>`.
If `pip install --require-hashes` fails with a **hash** error, stop: a dependency doesn't match
its pinned hash.

## 6. Configuration and secrets

```bash
cd /opt/procurement/deploy && cp env.example .env && chmod 600 .env
```

Edit `.env` and set the following. None of these values are secrets.

- `PT_VERSION`: the commit tag from step 5
- `PT_POSTGRES_IMAGE`: leave the value from `env.example`
- `PT_BASE_URL`: `https://<hostname>`
- `PT_OIDC_AUTHORITY`: `https://login.microsoftonline.us/<tenant-id>/v2.0`. The app accepts only tokens from
  this tenant, so it must hold your tenant ID (not `common` or `organizations`, which sign nobody in)
- `PT_OIDC_CLIENT_ID` (leave it empty to sign in without Entra, end of this step)
- `PT_SMTP_HOST` and `PT_MAIL_FROM`
- `PT_TIMEZONE`, only if business dates are not in `America/Chicago` (the default in `compose.yml`)

Create the secret files. The directory is private. The files are world-readable only inside
that private directory, because both the database container and the app container need to read
the database passwords.

The database has three logins, so a compromise of the app cannot switch off the append-only audit
trigger: `pt_admin` (bootstrap superuser, used only inside the `db` container), `pt_owner` (owns the
tables, used only by the one-shot `migrate` service) and `pt_app` (what the app and mailer use; it can
read and write rows, but on `audit_events` only read and insert). Each has its own password file.

```bash
mkdir -m 700 secrets && for f in db_admin_password db_owner_password db_password; do python3 -c "import secrets; print(secrets.token_urlsafe(32))" > secrets/$f && chmod 444 secrets/$f; done
```

`db_password` is the app login's password. The roles are created the first time the `db` volume is
created (`deploy/db-init/10-roles.sh`); changing the files later does not change the roles (see
`operations.md`, rotating the database password).

```bash
cp app_secrets.example.sh secrets/app_secrets.sh
```

Edit `secrets/app_secrets.sh` and fill in:

- `PT_SESSION_SECRET`: generate it with the command in the file's comment
- `PT_OIDC_CLIENT_SECRET`: the value from step 1.4 (leave it empty without Entra)
- the SMTP login, if your relay needs one
- `PT_SAM_API_KEY`, if you have one. Without it, vendors are checked in SAM.gov by hand. The
  `app` and `mailer` containers call `https://api.sam.gov` directly. The image does not trust a
  TLS-inspection CA at run time, so exempt `*.sam.gov` from inspection, or the checks fail
  (each is recorded as "lookup failed" and the vendor stays due).

Then make it read-only:

```bash
chmod 444 secrets/app_secrets.sh
```

Never paste these values into a ticket or chat.

### Signing in without Entra

Until the Entra app registration (step 1) exists, production can run on local email + password
accounts. Only someone who can edit `.env` on the server can turn this on; nothing in the app can.

- In `.env`: `PT_REQUIRE_ENTRA=false`, `PT_LOCAL_AUTH=true`, `PT_LOCAL_ADMIN_EMAIL` (the first
  admin's email) and, optionally, `PT_LOCAL_ADMIN_NAME`. Leave `PT_OIDC_CLIENT_ID` and the client secret
  empty: production signs in with Entra or with local accounts, never both, and refuses to start otherwise.
- In `secrets/app_secrets.sh`: `PT_LOCAL_ADMIN_PASSWORD`, 12 or more characters, not containing the
  email name. Step 8 creates this admin with both admin roles; rerunning step 8's command resets the
  admin's password to the one in this file.
- The first admin adds everyone else under **Users** and gives each a temporary password, which
  they change at first sign-in. Give roles, limits and groups before setting the password: an admin
  can't give approval authority to an account whose password that admin has set.

What it costs: local accounts have no multi-factor sign-in, and the admin knows each temporary
password until its owner changes it. The app logs a warning at every start, and the preflight shows
one.

Moving to Entra later: do step 1, fill in `PT_OIDC_AUTHORITY`, `PT_OIDC_CLIENT_ID` and the client
secret, remove `PT_REQUIRE_ENTRA` and `PT_LOCAL_AUTH` from `.env`, and run `docker compose up -d`.
Each person's first Microsoft sign-in links to their existing account by email.

## 7. Preflight, then start

```bash
cd /opt/procurement/deploy && ./preflight.sh
```

Expect: every line `PASS` and "All checks passed". Each `FAIL` line says what to fix; fix it and
run the preflight again. It never prints secret values, so its output is safe to paste back.

```bash
docker compose up -d && docker compose ps
```

Expect after about a minute: `db` and `app` are healthy, `migrate` has exited with code 0 (it applies the
database migrations, then stops), and `mailer` and `proxy` are running. If `app` does not start, check
`docker compose logs migrate` first; if it keeps restarting, run:

```bash
docker compose logs app --tail 50
```

A line starting with `Refusing to start:` says exactly which setting is missing.

## 8. Load the starting reference data

```bash
docker compose exec app sh -c '. /run/secrets/app_secrets && export PT_DATABASE_URL="postgresql+psycopg://pt_app:$(cat /run/secrets/db_password)@db/procurement" && python -m app.cli seed && python -m app.cli bootstrap-local-admin && python -m app.cli check-config'
```

Expect: a list of `added ...` lines, `Local admin <email> ready` when signing in without Entra (otherwise
`Local admin not configured ...; skipping.`), then exit code 0. This loads the accounts, projects and
locations from the PR Request Form, the Finance, HR / Executive and Executive groups, and the
default routing.

## 9. Configure in the app (as an admin)

1. Sign in at `https://<hostname>` with an account that has `Procurement.Admin` or `Finance.Admin`
   (without Entra: the local admin from step 6).
2. **Users:** add project leads, program leads and group members by email (name as
   "Last, First") if they haven't signed in yet.
3. **Reference data → Projects:** set the Project Lead and Program Lead for each active project.
4. **Routing → Approval groups:** add members to Finance, HR / Executive and Executive. Put at
   least two people in each.
5. **Routing → Dollar threshold:** enter the amount that triggers the Executive step, or leave
   it blank to turn it off.
6. **Routing → Thresholds, reminders and numbering:** check the cost-increase tolerance
   (default 15%), the price-reasonableness threshold (placeholder $10,000), the reminder and
   escalation days (2 and 5), and the SAM check age (30 days).
7. **Routing → Approval groups:** add at least two people to **IT / Security**. IT hardware and
   software purchases are reviewed by this group first.
8. **Routing → Purchase categories:** adjust the list and which categories need a review.
9. **Reference data → Projects:** for Direct projects, enter the prime contract number, DPAS
   rating (if rated) and flowdown clauses.
10. **Reference data → Accounts:** tick "Asset-tagged" on accounts whose purchases must be tagged.
11. **Users:** set approval limits for anyone with a spending-authority limit.
12. **Vendors:** add your regular vendors with UEI, CAGE and business size. With an API key, press
    **Check SAM.gov** on each (or run `dc exec app python -m app.cli sam-check --due`); without
    one, record today's SAM.gov exclusion check by hand. Under **SAM.gov check settings**, check
    the expiry warning (30 days), the re-check age (25 days) and the daily check limit (300).

13. **Import → PR Log:** upload the current PRLog.xlsx to bring in existing PRs and history.
    Review the preview: who becomes a placeholder, and which projects, accounts and vendors are
    new. Then apply. Afterwards, on the Users page, set real emails for the placeholders.

The `mailer` container also sends approval reminders and escalations once an hour and, with an
API key, re-checks vendors in SAM.gov when they are due. No extra scheduled job is needed.

## 10. Smoke test

1. As a normal user, create a small Indirect request and submit it. Expect a PR number such as
   `001-27`, and an email to the HR / Executive group.
2. Approve it as an HR / Executive member, then as a Finance member. Expect status
   *Approved – awaiting order*, and an email to the requestor.
3. As Procurement, admin-edit the request: add a PO number, then move it to Ordered.
4. Export the PR Log CSV from the Admin page and open it in Excel.

## 11. Backups and monitoring

- Back up the database nightly:

  ```bash
  docker compose exec -T db pg_dump -U procurement procurement | gzip > /backup/procurement-$(date -u +%Y%m%dT%H%MZ).sql.gz
  ```

- Back up the `procurement_uploads` volume, or snapshot the VM.
- Add the VM to the ATO repo inventory so ConMon covers it: patching, STIG scans and log
  forwarding. Container logs are written in UTC.

## Upgrading later

Run `git pull`, rebuild with the new commit tag (step 5), set `PT_VERSION` in `.env`, then
`docker compose up -d`. Database migrations run automatically when the app starts. Take a
`pg_dump` first.
