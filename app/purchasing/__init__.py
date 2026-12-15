"""After approval: buyer assignment, ordering checks, receiving, invoices, assets and closeout.

Like app/workflow.py, every function here audits what it changes and queues any email in the
same transaction. Callers commit.

The package re-exports every public name, so callers keep using ``purchasing.<name>``.
"""

from app.purchasing.common import AFTER_ORDER, PR_NUMBER_RE, PURCHASING, effective_status
from app.purchasing.fulfilment import (
    add_assets,
    add_invoice,
    assets_required,
    closeout_problems,
    record_receipt,
    set_invoice_status,
)
from app.purchasing.ordering import (
    assign_buyer,
    on_ordered,
    order_advice,
    order_blockers,
    order_problems,
    sam_problems,
)
from app.purchasing.procedure import (
    accept,
    add_quote,
    assign_po_number,
    assign_rfq_number,
    can_review_po,
    po_required,
    record_po_executed,
    require_procurement,
    require_working,
    return_to_requestor,
    review_po,
    rfq_required,
    select_quote,
    submit_po_for_review,
    update_rfq,
)
from app.purchasing.views import checklist, procurement_view, stage

__all__ = [
    "AFTER_ORDER",
    "PR_NUMBER_RE",
    "PURCHASING",
    "accept",
    "add_assets",
    "add_invoice",
    "add_quote",
    "assets_required",
    "assign_buyer",
    "assign_po_number",
    "assign_rfq_number",
    "can_review_po",
    "checklist",
    "closeout_problems",
    "effective_status",
    "on_ordered",
    "order_advice",
    "order_blockers",
    "order_problems",
    "po_required",
    "procurement_view",
    "record_po_executed",
    "record_receipt",
    "require_procurement",
    "require_working",
    "return_to_requestor",
    "review_po",
    "rfq_required",
    "sam_problems",
    "select_quote",
    "set_invoice_status",
    "stage",
    "submit_po_for_review",
    "update_rfq",
]
