"""Lists are paged and cost a constant number of queries, however many requests exist."""

from __future__ import annotations

import re

from sqlalchemy import event, select

from app.db import get_engine
from app.models import PurchaseRequest, RequestStatus, Vendor
from tests.conftest import login
from tests.test_workflow import make_request


def add_requests(db, users, n, start=0):
    for i in range(start, start + n):
        r = make_request(db, users["requestor"])
        r.status, r.pr_number, r.title = RequestStatus.APPROVED, f"{i + 1:03d}-27", f"Item {i + 1:03d}"
    db.commit()


class QueryCounter:
    def __enter__(self):
        self.n = 0
        event.listen(get_engine(), "before_cursor_execute", self._count)
        return self

    def __exit__(self, *a):
        event.remove(get_engine(), "before_cursor_execute", self._count)

    def _count(self, *args):
        self.n += 1


def test_the_request_list_is_paged_and_keeps_filters(client, db, users):
    add_requests(db, users, 120)
    login(client, users["buyer"])
    first = client.get("/admin").text
    assert first.count('<td><a href="/requests/') == 50
    assert "Showing 1–50 of 120" in first and "Page 1 of 3" in first and "Older →" in first and "← Newer" not in first
    third = client.get("/admin?page=3").text
    assert "Showing 101–120 of 120" in third and third.count('<td><a href="/requests/') == 20 and "Older →" not in third
    assert "page=2" in third and "← Newer" in third
    assert "Page 3 of 3" in client.get("/admin?page=999").text, "a page past the end shows the last page"
    assert "Page 1 of 3" in client.get("/admin?page=abc").text and "Page 1 of 3" in client.get("/admin?page=-4").text
    filtered = client.get("/admin?status=approved&q=Item&page=2").text
    assert (
        re.search(r'href="/admin\?status=approved&amp;q=Item&amp;page=3"', filtered)
        or "status=approved&q=Item&page=3" in filtered
    )
    assert client.get("/admin?q=Item 007").text.count('<td><a href="/requests/') == 1


def test_list_and_export_queries_do_not_grow_with_the_number_of_requests(client, db, users):
    login(client, users["buyer"])
    add_requests(db, users, 10)
    counts = {}
    for path in (
        "/admin",
        "/admin/export/pr-log.csv",
        "/admin/export/procurement-logs.xlsx",
        "/admin/reports",
        "/admin/queue",
    ):
        with QueryCounter() as q:
            assert client.get(path).status_code == 200
        counts[path] = q.n
    add_requests(db, users, 40, start=10)  # five times as many requests
    for path, before in counts.items():
        with QueryCounter() as q:
            assert client.get(path).status_code == 200
        assert q.n <= before + 4, f"{path}: {before} queries for 10 requests but {q.n} for 50: a per-row query is back"


def test_vendor_search_and_paging(client, db, users):
    for i in range(130):
        db.add(Vendor(name=f"Vendor {i:03d}", uei=f"UEI{i:09d}"))
    db.add(Vendor(name="Needle Industries", cage="9X9X9"))
    db.commit()
    login(client, users["buyer"])
    page1 = client.get("/admin/vendors").text
    assert "Showing 1–100 of 131" in page1 and 'name="q"' in page1
    assert "f-vendor-new" in page1, "the add-a-vendor row is on the first page"
    page2 = client.get("/admin/vendors?page=2").text
    assert "Showing 101–131 of 131" in page2 and "f-vendor-new" not in page2
    found = client.get("/admin/vendors?q=needle").text
    assert "Needle Industries" in found and "Vendor 001" not in found
    assert "Needle Industries" in client.get("/admin/vendors?q=9x9x9").text, "search covers the CAGE code"
    assert db.scalar(select(PurchaseRequest.id)) is None  # (no requests were created by this test)
