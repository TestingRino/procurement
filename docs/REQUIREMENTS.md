# Requirements

Requirements added from 2026-12-10 onward. Each has tests named `test_REQ_###_<description>`; earlier behaviour is described in `docs/WORKFLOW.md` and `docs/DECISIONS.md` and covered by the existing tests.

ID ranges are reserved per piece of work so branches can add rows without colliding.

## Security fixes (REQ-001 to REQ-019)

| ID | Requirement | Tests |
|---|---|---|
| REQ-001 | A request is never approved without an independent approver: a step whose approver is the requestor becomes unassigned for an admin to reassign, never skipped. | `test_REQ_001_single_person_routing_cannot_auto_approve`, `test_REQ_001_unassigned_self_step_can_be_reassigned_to_another_approver`, `test_REQ_001_duplicate_skip_is_backed_by_a_real_approval` |
| REQ-002 | An uploaded Excel PR form or PR Log is refused before parsing when it is over the upload limit or unpacks past a cap; a form with too many or too large pictures is refused; the form import runs off the event loop. | `test_REQ_002_*` in `tests/test_history_import.py` |

## SAM.gov vendor register (REQ-020 to REQ-039)

| ID | Requirement | Tests |
|---|---|---|
