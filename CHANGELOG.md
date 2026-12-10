# Changelog

All notable changes to this project are recorded here. Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- `CLAUDE.md`, `PROJECT_LOG.md` and this changelog.
- SAM.gov vendor register: check a vendor from Admin → Vendors, results (Clear, Review, Flag) with reasons, history with evidence files, filters, and settings for the expiry warning, re-check age and daily limit.
- Daily SAM.gov re-check in the mail worker and a `sam-check` command.
- Vendor register sheet in the logs export.
- `PT_SAM_API_KEY`, `PT_SAM_API_HOST` and `PT_SAM_DEMO` settings.
- `docs/REQUIREMENTS.md`: requirements from 2026-12-10 onward, with their tests.

### Changed
- Ordering is blocked while the vendor's SAM.gov result is Flag or Review, as well as when it is marked excluded or its registration has expired. During the pilot, a buyer can override these with a reason, which is audited.
- `verify-files` also checks the evidence saved by SAM.gov checks.
- Migration 0008 adds the `vendor_checks` table and the SAM.gov columns on vendors and settings.

## [0.1.0] - 2026-12-04

### Added
- Initial import of the Procurement Tracker: purchase requests, approvals, purchasing lifecycle, imports, reports, audit file, smoke-landing staging configuration.
