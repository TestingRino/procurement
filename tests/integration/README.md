# Integrated scenario tests

Full-stack tests of the on-prem deployment. They run `deploy/compose.yml` with a staging override, from empty volumes, and drive the app through its web pages the way people use it. They also run the operations scripts (backup, restore drill, deployment verifier) against that stack.

The pytest suite tests the code; these test the deployed system. They are scripts, not pytest tests, so `pytest` does not collect them. Run them before a release and after any change to `deploy/`.

## Run

You need:
- Docker with Compose 2.24 or newer;
- `openssl` and `python3`;
- a Python with the app's requirements for the scenario scripts (they use `httpx` and `openpyxl`).

```bash
PYTHON=~/miniconda3/envs/procurement-dashboard/bin/python tests/integration/run_all.sh
```

- **Image.** If `procurement-tracker:<current commit>` doesn't exist, the script builds it. After changing code, rebuild it or set `PT_VERSION`.
- **What it starts.** The stack is the Compose project `ptinteg`. The proxy listens on https://127.0.0.1:18443 only.
- **How long.** About 5 minutes.
- **Exit status.** 1 if any check failed. The last lines are a summary.
- **Clean up.** `tests/integration/dc --profile tools down -v` removes the containers and volumes.

### The work folder

`INTEG_WORK` (default `~/.cache/procurement-integ`) is made by `prepare.sh` and never committed. It holds:
- `pw/`: generated database and app passwords, readable only by you;
- `tls/`: a self-signed certificate for localhost;
- `stack.vars`: the stack's settings;
- `evidence/`: the run's evidence;
- `backups/`.

Delete it to start over with new passwords. The local admin's password is in `pw/app_env.sh`. The demo people change their temporary passwords to `integration walk-through 2026` on first sign-in. That password is only for this throwaway stack, which listens on localhost only.

`prepare.sh` reads the PostgreSQL pin from `deploy/env.example`. Set `PT_POSTGRES_IMAGE` to override it.

## Scenarios

| Script | Covers |
|---|---|
| `run_all.sh` | Run sheet step 8 as the app role: `seed`, `demo-users`, `demo-data`, `bootstrap-local-admin`, `check-config` |
| `setup_people.py` | The local admin sets each demo person's temporary password; each person signs in and changes it |
| `s1_lifecycle.py` | A $12,000 Direct request through every role. Three approvals; Procurement accepts; SAM.gov Clear vendor; files; RFQ with two quotes; PO reviewed by a second buyer; ordered. The orderer is refused marking it paid. Then received, asset tags, paid, closed, and the audit zip |
| `s2_separation.py` | The requestor's own approval step waits unassigned. An admin cannot raise their own limit, join an approval group, take a delegation, become a project lead, or accept their own request (including by direct POST). The admin who set a password cannot grant that account an admin role. A requestor gets 403 on admin pages; an uninvolved person gets 404 on others' requests |
| `s3_sam.py` | SAM.gov register on the fictional data: Clear, Review and Flag; filters; history and evidence downloads; settings validation; requestors refused. The order gate refuses a Flag vendor; the override needs a reason, and with one it orders. The export has the Vendor register sheet |
| `s4_imports.py` | PR Log import (preview, apply; a re-import skips what is already there). A 26 MB upload and an .xlsx that unpacks past 150 MB are refused. Projects import. PR Log CSV export |
| `s5_ops.sh` | Operations, listed below |

`s5_ops.sh` checks:
- the app role cannot change or empty the audit and check history, or change the schema version;
- the deep health check through the proxy;
- queued email is sent;
- the mail worker's SAM.gov check saves its evidence where the app reads it (`verify-files`);
- the proxy reaches the app after it restarts on a new address;
- data survives the restart;
- `deploy/backup.sh`, and `deploy/restore-drill.sh` with its defaults;
- the mailer reports healthy;
- `scripts/verify_deployment.py --profile staging` passes.

Every browser step is logged to `evidence/steps.jsonl`: who, what, HTTP status and the flash messages shown.

## Not covered

- **Real data.** The scenarios use the demo data and fictional SAM.gov records.
- **Live services.** Live SAM.gov, Entra sign-in and an SMTP relay are not used: local accounts, the `log` mail backend.
- **Central log store and monitoring.** `hooks/logchk.sh` and `hooks/mon.sh` stand in for them, using the app container's log and Docker's health status. On a real server, pass `verify_deployment.py` hooks that query the real systems.

## Files

| File | Purpose |
|---|---|
| `run_all.sh` | Entry point: fresh stack, data steps, all scenarios, summary |
| `prepare.sh` | Creates the work folder |
| `dc`, `override.yml` | `docker compose` for this stack |
| `drv.py` | Browser-like driver: reads the app's own forms, submits them, logs each step |
| `hooks/` | Log-store and monitoring hooks for `verify_deployment.py` |
