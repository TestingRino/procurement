# Release pipeline: how the production-readiness review becomes a gate

A deployment may go ahead only if every stage below passes. Nothing here is a person remembering to check:
each rule is a command that exits non-zero when it fails, and the last stage produces an evidence file for the
assessor. Where the repo can't know your environment (your SIEM, your monitoring), the pipeline runs **your**
commands and requires them to succeed.

```
 developer ── pull request ──▶ [1] PR gate ──▶ merge to main ──▶ [2] release gate ──▶ mirror to the boundary
                                                                                          │
   ┌───────────────────────────────────────────────────────────────────────────────────────┘
   ▼
 [3] boundary build + preflight ──▶ deploy ──▶ [4] verify deployment (strict) ──▶ [5] evidence archived
                                                                                          │
                                                       quarterly: [6] drills and restore test
```

| Stage | Where it runs | What it checks | Blocks? |
|---|---|---|---|
| **1. PR gate** | GitHub Actions, job `test` in `.github/workflows/ci.yml` | Lint; the whole test suite on SQLite **and** PostgreSQL 16 (including the concurrency tests); migrations up/down/up on both; `alembic check`; seed and `check-config`. The suite includes the **contract tests**: every state-changing route has CSRF; no route answers anonymously except the allowlist; every admin route refuses ordinary users; security headers on every response; no stack traces in errors; every container has a health check; the monitoring runbook describes every health check and log stream | Yes |
| **2. Release gate** | GitHub Actions, job `release-gate` | Secret scan (gitleaks); configuration scan (trivy); builds the image; image scan (CRITICAL blocks, HIGH is reported); starts the image like staging and runs `scripts/verify_deployment.py` against it | Yes (HIGH image findings: see below) |
| **3. Boundary build and preflight** | The GitLab pipeline inside the boundary; `deploy/preflight.sh` on the VM | Rebuild from the mirrored `main` (never trust an image built outside), repeat the scans with the HIGH rule enforced, then preflight: certificate, DNS, sign-in settings, SMTP reachability, no missing secrets | Yes |
| **4. Verify the deployment** | After deploy, against the real URL | `scripts/verify_deployment.py --profile production --require-evidence`: health, deep health, security headers, cookie flags, TLS expiry, **log marker found in your SIEM**, **monitoring sees the service**, backup recent | Yes. Failed: roll back or fix forward; do not announce go-live |
| **5. Evidence** | The pipeline's artifacts | The JSON report from stage 4, the stage 3 scan reports, the restore-drill output | n/a |
| **6. Periodic** | On a schedule | Quarterly restore drill and alert fire drills ([monitoring.md](monitoring.md#fire-drills-quarterly-and-after-any-change-to-logging-or-monitoring)); the verifier weekly against production | Raise a ticket on failure |

The HIGH-severity rule: pull-request CI warns on HIGH image vulnerabilities (so unrelated work isn't stopped by a
base-image advisory) but **the boundary pipeline fails on them**. Today three such advisories are open; see
`docs/TOOLING.md`.

## Stage 4 in detail: the verifier

```bash
python scripts/verify_deployment.py \
  --url https://procurement.example.internal \
  --profile production \
  --require-evidence \
  --log-check-cmd     './pipeline/siem-find-marker.sh' \
  --monitor-check-cmd './pipeline/monitoring-status.sh procurement' \
  --backup-dir /backup \
  --json evidence.json
```

Hooks are programs, run without a shell: the command is split like a shell command, but `$MARKER` and `$TARGET_URL` are *not* expanded in it. The program reads them from its environment (`MARKER` is the probe marker to find, `TARGET_URL` the service address). For pipes or redirects, put them in a script and pass the script's path.

The verifier needs only Python 3.12; no packages. If your internal CA is not in the system store, set `SSL_CERT_FILE` or pass `--cafile`.

**The two hooks are yours to write.** Each receives `$MARKER` (a unique string such as `PTCHK-1a2b3c4d5e6f`) and
`$TARGET_URL`, and must exit 0 only on success. Examples of what they do:

- `siem-find-marker.sh`: query your SIEM's API or search for `$MARKER` and exit 0 when a log line containing it is
  found. The script retries for up to `--log-wait` seconds (default 90) because forwarders lag. A passing hook proves
  the application → container log → forwarder → SIEM path.
- `monitoring-status.sh`: ask the monitoring system whether the `/health/deep` check for this service exists and is
  currently green; exit 0 only then. This proves the service is actually being watched, not just healthy.

Hooks run with the pipeline's credentials; keep any token they need in the pipeline's secret store, never in the repo.
Without `--require-evidence`, a missing hook is a skipped check; with it, a missing hook **fails** the run. Use it
in production.

Exit codes: `0` passed, `1` a required check failed, `2` the deployment could not be reached.

### Example boundary job (GitLab CI), to adapt

This is an illustration. Your runner tags, secrets and artifact settings will differ.

```yaml
verify-deployment:
  stage: verify
  image: python:3.12-alpine        # pin by digest in your pipeline
  needs: [deploy-production]
  script:
    - python scripts/verify_deployment.py --url "$PROD_URL" --profile production --require-evidence
        --log-check-cmd './pipeline/siem-find-marker.sh'
        --monitor-check-cmd './pipeline/monitoring-status.sh procurement'
        --json evidence.json
  artifacts:
    when: always
    paths: [evidence.json]
    expire_in: 3 years              # keep as assessment evidence
```

The backup check (`--backup-dir`) must run on the VM. Run it from a scheduled job on the VM itself, or leave it out
here and rely on the "Backup missing" alert.

## Changing the gate

The gate is code, so changing a threshold is a reviewed merge request like any other change. Never "fix" a failing gate by:
adding an ignore file for a scanner, loosening a security header, making a hook always succeed, or turning off
`--require-evidence`. If a rule is wrong, change the rule in a pull request and say why. If a risk must be accepted,
record that decision (who, why, until when) in `docs/DECISIONS.md` and the change ticket.
