"""Lightweight fakes for the supabase-py fluent query builder, used to unit-test
service-layer functions without hitting a real Supabase project.

Every chain method (select/eq/limit/order/range/insert/upsert/update) returns
``self`` so call chains of any shape work; only ``execute()`` produces a
result, taken from whatever was queued for that table. Filters are no-ops,
but ``range(start, end)`` is honoured (one-shot slice on the next execute) so
paging loops terminate and page boundaries can be tested.
"""

from __future__ import annotations

from typing import Any


class FakeResult:
    def __init__(self, data: Any) -> None:
        self.data = data


class FakeQuery:
    def __init__(self, data: Any = None) -> None:
        self._data = data if data is not None else []

    def select(self, *a, **k):
        return self

    def eq(self, *a, **k):
        return self

    def is_(self, *a, **k):
        return self

    def in_(self, *a, **k):
        return self

    def neq(self, *a, **k):
        return self

    def contains(self, *a, **k):
        return self

    def gte(self, *a, **k):
        return self

    def lte(self, *a, **k):
        return self

    def limit(self, *a, **k):
        return self

    def order(self, *a, **k):
        return self

    def range(self, start, end, *a, **k):
        # Mirror PostgREST paging: the next execute() returns only rows
        # [start, end] (inclusive). Stored as a one-shot window rather than
        # slicing _data, because the same FakeQuery is reused for every call
        # on a table — a paging loop must still see the full set next time.
        self._range = (start, end)
        return self

    def maybe_single(self, *a, **k):
        # Real postgrest-py sets Accept: application/vnd.pgrst.object+json,
        # which makes PostgREST return 406 (not 200-with-null) for zero
        # matching rows — the client raises APIError on that, it does NOT
        # return None gracefully. Mirror that exactly: raise on empty so
        # tests catch code that assumes maybe_single() is safe on a possibly
        # -empty table (it isn't — see earnings/service.py's recompute_balance
        # fix). On exactly one row, unwrap .data to that single dict.
        if not self._data:
            raise RuntimeError(
                "APIError: JSON object requested, multiple (or no) rows returned"
            )
        self._data = self._data[0]
        return self

    def insert(self, row, *a, **k):
        self.last_insert = row
        return self

    def upsert(self, row, *a, **k):
        # Single-row-per-key tables (e.g. blog_publish_credits): merge into
        # the existing row so a later execute() on this same FakeQuery
        # reflects the write, instead of staying stale. Bulk upserts (a list
        # of rows, e.g. song_stats import) are left as a no-op against
        # _data, matching the pre-existing behavior every current test
        # asserting on post-upsert reads (recompute_balance, etc.) already
        # depends on — only last_upsert is recorded for inspection.
        self.last_upsert = row
        if isinstance(row, list):
            return self
        if isinstance(self._data, list):
            self._data = [{**self._data[0], **row}] if self._data else [row]
        else:
            self._data = row
        return self

    def update(self, row, *a, **k):
        # Real Postgrest returns the updated row(s) from .execute(); mirror
        # that by merging into whatever rows are currently queued, so
        # service-layer code that reads res.data after an update sees the
        # change rather than the pre-update snapshot.
        self.last_update = row
        if isinstance(self._data, list):
            self._data = [{**item, **row} for item in self._data]
        else:
            self._data = {**self._data, **row}
        return self

    def delete(self, *a, **k):
        # Records the call; rows stay queued (filters are no-ops in this fake).
        self.deleted = True
        return self

    def execute(self):
        window = getattr(self, "_range", None)
        self._range = None
        if window is not None and isinstance(self._data, list):
            start, end = window
            return FakeResult(self._data[start:end + 1])
        return FakeResult(self._data)


class FakeClient:
    """``table(name)`` returns a pre-registered FakeQuery so tests can control
    exactly what each table returns, and inspect what was written to it."""

    def __init__(self, tables: dict[str, FakeQuery] | None = None) -> None:
        self._tables = tables or {}
        self.auth = FakeAuth()

    def table(self, name: str) -> FakeQuery:
        return self._tables.setdefault(name, FakeQuery())


class FakeGetUserResult:
    def __init__(self, email: str | None) -> None:
        self.user = FakeUser(email) if email is not None else None


class FakeUser:
    def __init__(self, email: str) -> None:
        self.email = email


class FakeAuth:
    def __init__(self) -> None:
        self.admin = FakeAdmin()


class FakeAdmin:
    def __init__(self) -> None:
        self._emails: dict[str, str] = {}

    def register_email(self, user_id: str, email: str) -> None:
        self._emails[user_id] = email

    def get_user_by_id(self, user_id: str) -> FakeGetUserResult:
        return FakeGetUserResult(self._emails.get(user_id))
