# Procurement Tracker

Tracks purchase requests (PRs) for **Direct** (project-charged) and **Indirect** (overhead / G&A)
expenses from request through approval, ordering and receipt. It replaces the Excel PR Request
Form, the Microsoft Form, and the PR Log spreadsheet.

- **Requestors** (about 70 people) fill in one web form with any number of line items, attach
  quotes, screenshots and specs, and follow their request's status.
- **Approvers** get an email when it's their turn and approve, return for changes, or reject.
  Each request has up to **4 approvers**:
  - **Direct:** Project Lead → Program Lead → Finance
  - **Indirect:** HR / Executive → Finance
  - **Over the dollar threshold:** an extra Executive step is added (you set the amount).
- **Procurement and Finance admins** see every request. They can edit any field, re-route,
  reassign, skip, add or remove approvers, restart approvals, and record PO, vendor and receipt
  details. They can also export the PR Log as CSV, and import projects and accounts from a
  Deltek CSV or Excel export, with a preview before anything is saved.
- **After approval:** a buyer queue, order checks (vendor list, SAM.gov exclusion check,
  price-reasonableness note, contract flowdowns), re-approval if the cost rises more than 15%,
  per-line receipt confirmed by the requestor, invoices and payments, asset tags, and a
  closeout checklist.
- **Approval controls:** IT / Security review for IT purchases, reminders and escalation,
  per-person approval limits, out-of-office delegation, and separation of duties for admins.
- **Reports** (spend, small-business share, cycle times) and a one-click **audit file** (ZIP)
  per request.
- **Bring in existing work:** import the PR Log (existing PRs and their history), or turn a
  filled-in Excel PR form into a draft.
- Every change goes into a permanent audit history. Uploaded files are kept with a SHA-256
  checksum and are never physically deleted through the app.

See [docs/WORKFLOW.md](docs/WORKFLOW.md) for the rules in plain language and
[docs/DECISIONS.md](docs/DECISIONS.md) for design choices and open questions.

## Stack

| Part | Choice |
|---|---|
| Hosting | On-prem vSphere: one Ubuntu 24.04 VM running Docker Compose (app, mailer, PostgreSQL 16, nginx) |
| App | Python 3.12, FastAPI, server-rendered Jinja2 pages, htmx 2.0.10 (served locally, no CDN) |
| Data | PostgreSQL, SQLAlchemy 2, Alembic migrations |
| Sign-in | Microsoft Entra ID (GCC High) via OIDC. Admin rights come from Entra app roles |
| Files | Local volume with random storage names. Always downloaded as attachments, never rendered inline |
| Email | Outbox table plus a separate mailer process sending through your SMTP relay |

## Run it locally (development)

```bash
uv venv .venv -p 3.12 && . .venv/bin/activate
```

```bash
uv pip sync --require-hashes requirements/base.txt requirements/dev.txt
```

```bash
alembic upgrade head && python -m app.cli seed && python -m app.cli demo-users
```

```bash
uvicorn app.main:app --reload
```

Then open http://localhost:8000. This defaults to SQLite and a **development login page** that
lets you pick a demo user (Riley Requestor, Pat ProjectLead, Frankie Finance (finance admin),
Bailey Buyer (procurement admin), and others). The development login is refused when
`PT_ENV=production`.

## Demo

[docs/demo/README.md](docs/demo/README.md) shows the whole workflow from one `docker run`, with
example people, requests and sample files, and no server, Entra, mail or SAM.gov key.

## Checks

```bash
ruff check app tests migrations && pytest -q
```

CI (`.github/workflows/ci.yml`) also confirms that the migrations match the models and that the
seed data produces a valid routing configuration.

## Staging (smoke-landing)

`.smoke.yml` deploys a demo-data staging copy to Cloud Run through smoke-landing. See
[docs/runbooks/smoke-landing.md](docs/runbooks/smoke-landing.md).

## Deploying

Follow [docs/runbooks/deploy-onprem.md](docs/runbooks/deploy-onprem.md). It is a numbered run
sheet: Entra app registration, VM, secrets, TLS certificate, first start, and smoke test.
