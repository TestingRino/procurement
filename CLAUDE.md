# CLAUDE.md

Guidance for Claude Code in this repository. The project's own rules come first: read `docs/PROJECT-RULES.md` before changing code.

## Project overview

- **Name:** Procurement Tracker (`procurement-dashboard` locally)
- **Purpose:** tracks Direct and Indirect purchase requests from request through approval, order, receipt and closeout. It replaces the SharePoint PR tracker, the Excel PR form and the PR Log.
- **Stack:** Python 3.12, FastAPI, Jinja2 + htmx, SQLAlchemy 2, Alembic, PostgreSQL 16 (SQLite for local runs), Entra ID OIDC.
- **Environment:** conda env `procurement-dashboard` (Python 3.12, `requirements/*.txt` installed with `--require-hashes`, plus `pytest-cov` for the merge gate).
- **Status and history:** `PROJECT_LOG.md`; changes: `CHANGELOG.md`.
- **Source-of-truth docs:** `docs/DECISIONS.md` (product decisions), `docs/WORKFLOW.md` (rules in plain language), `docs/TOOLING.md` (pins), `docs/runbooks/`.

## Commands

```bash
P=~/miniconda3/envs/procurement-dashboard/bin/python
$P -m pytest -q                                   # SQLite; PT_TEST_DATABASE_URL=... for PostgreSQL
$P -m pytest --cov=app --cov-report=term-missing
ruff format app tests migrations scripts && ruff check app tests migrations scripts
$P -m alembic upgrade head && $P -m alembic check  # after any model change
$P -m uvicorn app.main:app --reload               # dev login, SQLite
PYTHON=$P tests/integration/run_all.sh           # full on-prem stack, scenarios 1-5 (~5 min)
```

## Architecture

| Component | Path | Responsibility |
|---|---|---|
| Approvals and status | `app/workflow.py` | every approval and status change, audited, emails queued in the same transaction |
| Purchasing | `app/purchasing/` | buyer, order checks (`ordering`), procedure steps 6-15 (`procedure`), receipts to closeout (`fulfilment`), panel and stage (`views`) |
| Vendor register | `app/sam/` | SAM.gov client and rules copied from vendor-check (`sam`, `assess`, `demo`), checks and evidence (`register`), `VendorCheck` (`models`) |
| Models | `app/models.py`, `migrations/` | schema; Alembic migrations reviewed by hand |
| Web | `app/web/`, `app/web/admin/` (one module per admin section) | routes only; never set `status` or step `state` directly |
| Imports | `app/importer.py`, `app/history_import.py` | Deltek lists, historic PR Log, Excel PR forms |
| Worker | `app/cli.py` | mailer loop, reminders and escalations, SAM.gov re-checks; `sam-check` command |

## Testing

- pytest; coverage of changed files ≥ 80% (≥ 90% for money handling).
- New tests are named `test_REQ_###_description` and listed in `docs/REQUIREMENTS.md`. Existing tests keep their names until they are touched.
- Never tune a test to pass; fix the code.
- `tests/integration/` drives the full compose stack through the web pages (scripts, not pytest; see its README). Run it before a release and after any change to `deploy/`.

## Branches and pull requests

- The repo belongs to the other developer (`TestingRino/procurement`). Work follows his process: a feature branch, pushed by the operator, and a pull request that he reviews and merges on GitHub. `mq` is not used here.
- One session, one worktree: `git worktree add ../procurement-dashboard-<topic> -b <type>/<topic>`. Sessions never push.
- Commits carry the `RLdev000` noreply identity (set in `.git/config`; the pre-commit hook checks it). Nothing scrubs pushes to GitHub, so keep corporate names, emails and real contract numbers out of files and commit messages.
- Before handing a branch over: `ruff format --check`, `ruff check`, the full test suite, and coverage of changed files of 80% or more.
- **Size is a guideline:** aim for files under 300 lines (500 at most) and functions under 20 lines. Split a module before adding a feature to one that is already over; small fixes may go in place.

## Decision boundaries

### Default decisions (do not ask)

- `ruff format` + `ruff check` only; never Black or isort.
- Google-style docstrings on new public functions; type hints on all new functions.
- Conventional commits; atomic changes.
- Follow `docs/PROJECT-RULES.md` (state changes through `app/workflow.py` / `app/purchasing/`, `Decimal` money, UTC, strict CSP, pinned dependencies).

### Decision gates (ask first)

- Architecture changes across more than 3 files.
- Deleting or renaming a public interface (routes, CLI commands, export columns).
- New dependencies in `requirements/*.in`.
- Model changes and migrations.
- Anything touching `.env`, `deploy/secrets/` or credentials.
- New top-level directories.

## Common patterns

- **SAM.gov checks report, people decide.** A Clear, Review or Flag result prompts a person. During the pilot every result can be overridden with a recorded reason (`PROJECT_LOG.md` § Decisions, 2026-12-10). Tests use the demo data (`PT_SAM_DEMO` or `app.sam.demo.getter`) and never call SAM.gov; the API key is scrubbed from everything saved.
- **No corporate names, emails or real contract numbers in tracked files.** The repo is published. Use `example.com` and obviously fictional identifiers.
