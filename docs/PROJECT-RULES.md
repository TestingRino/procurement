# Project rules — Procurement Tracker

Source-of-truth files: `docs/DECISIONS.md`, `docs/WORKFLOW.md`, `docs/TOOLING.md`, `docs/runbooks/deploy-onprem.md`.

## What this is
Web app that tracks Direct and Indirect purchase requests from request through approval, order
and receipt, for about 70 requestors. It is hosted on-prem (vSphere VM, Docker Compose) inside
the corporate boundary.

## Rules
- **No secrets in the repo**, including examples and tests. Runtime secrets come from `deploy/secrets/` on the server.
- **Every state change goes through `app/workflow.py` (approvals, status) or `app/purchasing.py`
  (buyer, receipts, invoices, assets, closeout)** so that it is audited and its emails are
  queued in the same transaction. Routes never set `status` or step `state` directly.
- **Cost increases:** compare `approval_amount` against `tolerance_limit()`; never against the
  raw total.
- **At most 4 approval steps per round** (`MAX_APPROVERS`). Enforce it in the workflow, not only in the UI.
- **No self-approval, and one approval per person per round.**
- **Audit events and attachments are never hard-deleted** by the app.
- **Money is `Decimal`/`Numeric(14,2)`**, never float.
- **UTC everywhere.**
- **Pin everything:** hash-locked requirements with a two-week cool-down, image digests, and
  action SHAs. Record pins in `docs/TOOLING.md`.
- **Strict CSP:** no inline `<script>` or `style=` attributes. Put JavaScript in `app/static/app.js`.
- **Production refuses insecure configuration at startup** (`app/config.py`). Keep it that way.

## Conventions
- Python 3.12, `ruff check` clean, type hints, `pytest`.
- Model change: edit `app/models.py`, then run `alembic revision --autogenerate`, then review
  the generated migration. CI runs `alembic check`.
- Error messages tell the user what to do next.
- Commits: `<area>: <what>`.

## Checks before pushing
```bash
ruff check app tests migrations && pytest -q
```
