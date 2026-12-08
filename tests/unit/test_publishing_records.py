"""`publishing_queue()`: unresolved work and finished history are read as one set of records."""

from __future__ import annotations

import pytest

from family_librarian_lab.api import ApiResponse, FamilyLibrarianApi


def _api(queue, *history):
    api = FamilyLibrarianApi.__new__(FamilyLibrarianApi)
    pages = list(history)

    def request(method, path, **_):
        return ApiResponse(200, queue) if path.endswith("/queue") else pages.pop(0)

    api._request = request
    return api


def _queue(**rows):
    return {"libraryImports": [], "deliveries": [], "deliveryAttempts": [], **rows}


def _page(items, total, page=1):
    return ApiResponse(200, {"items": items, "totalCount": total, "page": page, "pageSize": 100})


def _row(identifier, status="Available", created="2026-01-01T00:00:00Z"):
    return {"id": identifier, "status": status, "createdAtUtc": created}


def test_finished_records_from_every_history_page_join_the_unresolved_ones():
    api = _api(
        _queue(libraryImports=[_row("pending", "Verifying")]),
        _page([{"libraryImport": _row("done", created="2026-01-02T00:00:00Z")}], 101),
        _page([{"delivery": _row("delivered", "Delivered")},
               {"deliveryAttempt": _row("a2", "Submitted"), "attempts": [_row("a2", "Submitted"), _row("a1", "Failed")]}],
              101, page=2),
    )
    records = api.publishing_queue()
    assert [row["id"] for row in records["libraryImports"]] == ["done", "pending"]
    assert [row["id"] for row in records["deliveries"]] == ["delivered"]
    assert sorted(row["id"] for row in records["deliveryAttempts"]) == ["a1", "a2"]


def test_work_that_finished_between_the_two_reads_appears_once_as_finished():
    api = _api(_queue(libraryImports=[_row("one", "Verifying")]), _page([{"libraryImport": _row("one")}], 1))
    assert [row["status"] for row in api.publishing_queue()["libraryImports"]] == ["Available"]


def test_a_host_without_history_keeps_what_the_queue_returned():
    api = _api(_queue(libraryImports=[_row("one")]), ApiResponse(200, {"non_json_bytes": 900}))
    assert [row["id"] for row in api.publishing_queue()["libraryImports"]] == ["one"]


def test_a_failing_history_read_is_not_treated_as_an_empty_history():
    api = _api(_queue(), ApiResponse(500, None))
    with pytest.raises(AssertionError, match="publishing history"):
        api.publishing_queue()
