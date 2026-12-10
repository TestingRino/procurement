# Requirements

Requirements added from 2026-12-10 onward. Each has tests named `test_REQ_###_<description>`; earlier behaviour is described in `docs/WORKFLOW.md` and `docs/DECISIONS.md` and covered by the existing tests.

ID ranges are reserved per piece of work so branches can add rows without colliding.

## Security fixes (REQ-001 to REQ-019)

| ID | Requirement | Tests |
|---|---|---|

## SAM.gov vendor register (REQ-020 to REQ-039)

| ID | Requirement | Tests |
|---|---|---|
| REQ-020 | Look a vendor up in SAM.gov by UEI, else CAGE, else name (entity and exclusions), and fetch its FAR/DFARS reps-and-certs PDF. The API key is sent only to https URLs on sam.gov and dropped on a redirect away from it | `tests/test_sam_client.py` |
| REQ-021 | Assess a lookup as Clear, Review or Flag, with a reason for each finding: registration status and expiry (warning window), exclusions, reps and certs, assistance-only registration, several or no matches, listed IDs that differ from SAM.gov | `tests/test_sam_rules.py` |
| REQ-022 | Each check is recorded: result, reasons, who ran it, live or demo, the SAM.gov record, and the evidence files (entity and exclusions responses, reps-and-certs PDF) with size and SHA-256. An audit event is written. The API key is never saved | `tests/test_sam_register.py` |
| REQ-023 | A check updates the vendor: last-checked date only when both lookups worked; registration expiry and exclusion mark from SAM.gov (a name-only match leaves the mark alone); UEI and CAGE only when blank (a listed value that differs gets Review) | `tests/test_sam_register.py` |
| REQ-024 | A request cannot be marked Ordered while the vendor is marked excluded, its registration has expired, or its latest result is Flag or Review, unless the buyer ticks the override and gives a reason (pilot); the override is audited. Every other order check still blocks | `tests/test_sam_order_gate.py` |
| REQ-025 | Admins see each vendor's latest result and reasons, filter by Flag, Review, due or expiring, run a check now, see every past check with its evidence files, and edit the expiry warning, re-check age and daily check limit (audited). Requestors cannot see the register | `tests/test_sam_pages.py` |
| REQ-026 | The mail worker re-checks due vendors (never checked, or last checked at least the re-check age ago) within the daily check limit, counting manual checks, and stops at the first failed lookup. `sam-check --vendor ID \| --due` runs checks from the command line | `tests/test_sam_register.py` |
| REQ-027 | The logs export has a Vendor register sheet. The file check (`verify-files`) covers check evidence | `tests/test_sam_pages.py` |
| REQ-028 | Checks run against SAM.gov with `PT_SAM_API_KEY`, or against fictional data with `PT_SAM_DEMO` (refused in production). With neither, a check says why it cannot run and the vendor page says checks are off | `tests/test_sam_register.py`, `tests/test_sam_pages.py` |
