"""Statuses and helpers shared by the purchasing modules."""

from __future__ import annotations

import re

from app.models import (
    PurchaseRequest,
    RequestStatus,
)

PR_NUMBER_RE = re.compile(r"^\d{3,4}-\d{2}$")

# Statuses where purchasing work happens. During a re-approval of a cost increase the request is
# IN_APPROVAL with resume_status set; receiving and invoicing can carry on meanwhile.
PURCHASING = {RequestStatus.APPROVED, RequestStatus.ORDERED, RequestStatus.RECEIVED}
AFTER_ORDER = {RequestStatus.ORDERED, RequestStatus.RECEIVED}


def effective_status(req: PurchaseRequest) -> RequestStatus:
    return req.resume_status if req.resume_status is not None else req.status
