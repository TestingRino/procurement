"""Admin (Procurement / Finance) pages: all requests, edit any field, re-route approvals,
procurement status, reference data, routing rules, users, vendors and the PR Log export.

Every module registers its routes on the one ``router`` in ``shared``; importing them here
registers them in this order."""

from app.web.admin import exports, imports, procedure, reference, requests, users, vendors  # noqa: F401
from app.web.admin.shared import admin_context, purchasing_context, router

__all__ = ["admin_context", "purchasing_context", "router"]
