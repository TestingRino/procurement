# Staging on smoke-landing (Cloud Run)

smoke-landing is the DevSecOps pipeline for apps under `github.com/TestingRino`. It scans this
repo (gitleaks, semgrep, trivy), builds the `Dockerfile`, deploys it to Cloud Run as a public
HTTPS staging site, checks `GET /health`, and runs an OWASP ZAP passive scan. Settings are in
`.smoke.yml`. **Production stays on-prem** (`docs/runbooks/deploy-onprem.md`); this is staging only.

## How staging differs from production

`PT_ENV=staging` (set in `.smoke.yml`) applies these rules (`app/config.py`, `docker/entrypoint.sh`):

| | Staging | Production |
|---|---|---|
| Sign-in | **Local email + password accounts** (`PT_LOCAL_AUTH=true`), plus "Sign in with Microsoft" when Entra is configured. The passwordless development login is refused | Entra ID only, unless the server's `.env` sets `PT_REQUIRE_ENTRA=false` (on-prem run sheet, step 6) |
| Entra settings missing | Fine: local accounts only | Refuses to start |
| No sign-in method at all | App starts; `/login` returns 503 so nobody can sign in | Refuses to start |
| `PT_SESSION_SECRET` missing | Random per container (sign-ins reset on restart), with a warning | Refuses to start |
| `PT_DATABASE_URL` missing | Throwaway SQLite in the container (lost on restart), with a warning | Refuses to start (PostgreSQL required) |
| Email | Written to the log (`PT_MAIL_BACKEND=log`) by a sender inside the container (`PT_RUN_MAILER=true`); see Admin → Email | SMTP relay, from the separate `mailer` service |
| Starting data | Loaded on every start (`PT_SEED_ON_START=true`, safe to repeat) | Loaded once by the run sheet |
| Demo requests | Loaded at start (`PT_SEED_DEMO_DATA=true`) unless already present: 8 example requests from draft to closed, with line photos, plus 3 imported history rows | Refused (`demo-data` exits 2) |

The image itself defaults to production rules: started with no settings at all, it refuses to run.

**Use staging for demo data only.** Don't enter real purchase requests, vendor details or
contract numbers there. Production is the on-prem deployment inside the corporate boundary.

## Settings

Non-secret settings are in `.smoke.yml` under `env:`. You can add these there once known:

| Name | Example | Notes |
|---|---|---|
| `PT_BASE_URL` | `https://procurement-tracker-xxxx.a.run.app` | The staging URL, known after the first deploy. Needed for sign-in redirects and email links |
| `PT_OIDC_AUTHORITY` | `https://login.microsoftonline.us/<tenant-id>/v2.0` | Entra tenant (not secret) |
| `PT_OIDC_CLIENT_ID` | GUID | Entra app registration (not secret) |

## Local accounts (testing)

- **First admin:** created at every start from `PT_LOCAL_ADMIN_EMAIL` (in `.smoke.yml`, currently
  `staging-admin@example.com`) and the `PT_LOCAL_ADMIN_PASSWORD` secret. It has both admin
  roles. Changing the secret changes the password at the next start.
- **Testers:** with `PT_SEED_DEMO_USERS=true` the example people (Riley Requestor, Pat ProjectLead,
  Frankie Finance, Bailey Buyer, …) exist, with their roles and groups, but have no password.
  Sign in as the admin, open **Users**, and set a **temporary password** for each tester. Each
  tester must choose their own password at first sign-in. For a new person, add them and give
  them their roles (tick Procurement/Finance admin) and approval groups **before** setting the
  temporary password: once an admin has set an account's password, only another admin can give
  that account roles or approval authority.
- **Safeguards:**
  - Passwords are scrypt-hashed and must be at least 12 characters.
  - Every failure shows the same message, so it never reveals which accounts exist.
  - An account locks for 15 minutes after 5 wrong passwords.
  - Admins can't change their own roles, or give themselves approval authority (delegation,
    a higher limit, a group, a routing rule, a project lead role); another admin must.
  - Separation of duties testers will notice: a step whose approver is the requestor waits for an
    admin to assign someone else; the admin who marks a request Ordered can't record its receipt
    for the requestor or mark its invoice paid.
  - Every password change is recorded in the audit history (never the password itself).
- **Entra too:** add `PT_OIDC_AUTHORITY`, `PT_OIDC_CLIENT_ID` (in `.smoke.yml`) and the
  `PT_OIDC_CLIENT_SECRET` secret. The sign-in page then also shows "Sign in with Microsoft".

## Secrets (Google Secret Manager, never in the repo)

| Name | Purpose | Needed to start? |
|---|---|---|
| `PT_SESSION_SECRET` | Signs the sign-in cookie (48+ random characters) | No: a random one is used, and sign-ins reset on restart |
| `PT_LOCAL_ADMIN_PASSWORD` | Password of the first local admin (12+ characters, not containing the email name) | No: the app runs, but nobody can sign in until it (or Entra) is set |
| `PT_OIDC_CLIENT_SECRET` | Entra app client secret | No: "Sign in with Microsoft" appears once it, the authority and client ID are set |
| `PT_DATABASE_URL` | PostgreSQL URL with password, for data that survives restarts | No: throwaway SQLite |
| `PT_SMTP_PASSWORD` | SMTP relay password, only if staging should send real email | No (staging logs email) |

### Generating them automatically

`scripts/staging-secrets.sh` creates `PT_SESSION_SECRET` and `PT_LOCAL_ADMIN_PASSWORD` with
random values and stores them through `smokectl`. Nobody types or sees them, and they are never
printed or written to disk. Secrets that already exist are kept unless you pass `--rotate`.
Run it in Cloud Shell, next to `~/smoke-landing`, from a checkout of this repo:

```bash
scripts/staging-secrets.sh --deploy
```

To read the admin password when you need to sign in (this needs permission to read secret values):

```bash
gcloud secrets versions access latest --secret smoke-procurement-PT_LOCAL_ADMIN_PASSWORD --project testingrino-smoke
```

Use `--rotate` to replace both secrets, for example after someone leaves the test group. That
signs everyone out and changes the admin password at the next deploy.

### Adding the optional ones by hand

Only if Entra sign-in should be offered too:

```bash
bin/smokectl secret set procurement PT_OIDC_CLIENT_SECRET
```

## Checking it like the gate does

```bash
docker build -t onboard-check .
```

```bash
docker run --rm -d --name onboard-check -e PORT=8080 -e PT_ENV=staging -e PT_SEED_ON_START=true -e WEB_CONCURRENCY=1 -p 8080:8080 onboard-check
```

Wait about 5 seconds (migrations and starting data), then:

```bash
curl -fsS http://localhost:8080/health
```

Expect `{"status":"ok"}`. The container runs as uid 10001 (`docker run --rm --entrypoint id onboard-check`).

**Why `/health` and not `/healthz`:** Cloud Run reserves URL paths that end in "z" (such as
`/healthz`) and answers them itself with 404, so they never reach the app. The app serves both:
`/health` for smoke-landing, and `/healthz` for on-prem and the container's own health check.
