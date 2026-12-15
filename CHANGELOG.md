# Changelog

All notable changes to this project are recorded here. Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- `CLAUDE.md`, `PROJECT_LOG.md` and this changelog.
- SAM.gov vendor register: check a vendor from Admin → Vendors, results (Clear, Review, Flag) with reasons, history with evidence files, filters, and settings for the expiry warning, re-check age and daily limit.
- Daily SAM.gov re-check in the mail worker (the mailer container now mounts the uploads volume for the check evidence) and a `sam-check` command.
- Changing a vendor's UEI or CAGE clears its SAM.gov result, so it is checked again before an order.
- Vendor register sheet in the logs export.
- `PT_SAM_API_KEY`, `PT_SAM_API_HOST` and `PT_SAM_DEMO` settings. The fictional SAM.gov records include the `demo-data` vendors.
- `docs/REQUIREMENTS.md`: requirements from 2026-12-10 onward, with their tests.
- `PT_REQUIRE_ENTRA=false` in the server's `deploy/.env` lets on-prem production sign in with local accounts instead of Entra (never both) until the Entra app registration exists (run sheet step 6, "Signing in without Entra"). Off by default; the preflight checks the local admin settings instead of Entra's. The sign-in and Users pages no longer call local accounts "for testing".
- `docs/demo/`: a walkthrough of the whole workflow from one `docker run`, its settings file (`docs/demo/env.example`, no secrets) and fictional sample files to import. Linked from the README.
- `PT_PILOT_ORDER_OVERRIDE` (on unless set): set false at pilot exit so a vendor marked excluded or with an expired registration can't be ordered from; Flag and Review keep the override with a reason.
- `docs/PRODUCTION-CHECKLIST.md` § Pilot exit: what the pilot relaxes and the setting that ends each.

### Changed
- `deploy/.env.example` is now `deploy/env.example`, so it shows in a directory listing. It also lists `PT_TIMEZONE`, `PT_SAM_API_HOST` and `PT_SAM_DEMO`. Copy it to `deploy/.env` as before.
- `deploy/env.example` now lists every setting, the optional ones commented out with their defaults.
- SQLite (development, the demo, staging) runs in WAL mode, so pages no longer fail with "database is locked" while the mail sender writes.
- The order override's wording no longer says "pilot" where it also applies after the pilot (Flag and Review).
- An approval step whose approver is the requestor waits for an admin to assign someone else; it is no longer skipped.
- Admins cannot give themselves approval authority (delegation, a higher limit, groups, routing rules, threshold and review groups, project leads), nor give it to an account whose password they set.
- The admin who places an order cannot also record its receipt for the requestor or mark its invoice paid.
- The app and mailer connect as a data-only database role (`pt_app`); migrations run as the owner in a one-shot `migrate` service. Three database password files. Migration 0008.
- Sign-in requires the Entra tenant configured in `PT_OIDC_AUTHORITY`; linking a pre-created account and email changes are audited.
- Ordering is blocked while the vendor's SAM.gov result is Flag or Review, as well as when it is marked excluded or its registration has expired. During the pilot, a buyer can override these with a reason, which is audited.
- `verify-files` also checks the evidence saved by SAM.gov checks.
- Migration 0009 adds the `vendor_checks` table (the app role can only read and add rows) and the SAM.gov columns on vendors and settings.

### Fixed
- Business dates are dates in `PT_TIMEZONE` (America/Chicago), not UTC. Before, anything dated "today" between 6 pm and midnight Central got the next day's date, and a request created the evening of 30 June took the next fiscal year's PR number. `PT_TIMEZONE` is required in staging and production; `compose.yml`, `.smoke.yml` and CI set it.
- Excel uploads are size-checked, unpacked-size-checked and picture-capped before parsing, and parsed off the event loop.
- The app role can read the migration version, so the deep health check passes with the role split.
- The restore drill's file check connects as the app role and runs as the user running the drill (it could not connect or read the files before).
- The proxy looks the app up again after the app restarts or is recreated (it answered 502 until restarted).
- The deployment verifier's certificate check uses `--cafile`.
- The mailer's health check loads the mailer's settings; it could not start before, so the mailer always reported unhealthy.
- On a new install, `migrate` waits for the real database server; the health check could pass during the first-start init scripts, and `docker compose up` then failed.

## [0.1.0] - 2026-12-04

### Added
- Initial import of the Procurement Tracker: purchase requests, approvals, purchasing lifecycle, imports, reports, audit file, smoke-landing staging configuration.
