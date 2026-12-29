"""Cascading email rename for the admin "change user email" action.

A user's email -- not their user_id -- is the join key for submissions, song
stats, the wallet, withdrawals, referral commissions and blog posts. Changing
only the login email would silently detach an artist from all of their money
and history, so every email-keyed table is rewritten together.

Two tables are *keyed* on the email (``artist_balances``, ``blog_publish_credits``)
so a plain UPDATE can collide with an existing row under the new address; those
are moved/merged explicitly. ``artist_balances.total_withdrawn`` in particular
encodes legacy baselines that ``recompute_balance`` cannot re-derive, so the row
is moved rather than rebuilt.

Failure handling: tables are renamed one after another; if any step fails,
everything already renamed is renamed back (best effort) and ``RenameError`` is
raised, so the caller never leaves the data split across two addresses silently.
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.supabase_client import get_service_client

_log = logging.getLogger(__name__)

# (table, email column) -- rows are matched with an exact, lowercased ``eq``.
# artist_balances / blog_publish_credits are handled separately (primary key).
SIMPLE_TABLES: tuple[tuple[str, str], ...] = (
    ("submissions", "user_email"),
    ("new_artist_queue", "user_email"),
    ("song_stats", "user_email"),
    ("withdrawal_requests", "user_email"),
    ("balance_adjustments", "user_email"),
    ("referral_earnings", "referrer_email"),
    ("blog_posts", "author_email"),
    ("notifications", "recipient_email"),
    ("blog_credit_purchases", "user_email"),
)
KEYED_TABLES: tuple[tuple[str, str], ...] = (
    ("artist_balances", "user_email"),
    ("blog_publish_credits", "user_email"),
)


class RenameError(Exception):
    """A rename step failed; ``rolled_back`` says whether the earlier steps were undone."""

    def __init__(self, message: str, *, table: str, rolled_back: bool) -> None:
        super().__init__(message)
        self.table = table
        self.rolled_back = rolled_back


def norm_email(value: str) -> str:
    return (value or "").strip().lower()


def _count(svc: Any, table: str, column: str, email: str) -> int:
    res = svc.table(table).select(column, count="exact").eq(column, email).limit(1).execute()
    count = getattr(res, "count", None)
    return count if isinstance(count, int) else len(res.data or [])


def preview(old_email: str, new_email: str) -> dict[str, int]:
    """Rows that would move per table, plus ``_conflicts`` = keyed rows already under the new email."""
    old, new = norm_email(old_email), norm_email(new_email)
    svc = get_service_client()
    counts = {t: _count(svc, t, c, old) for t, c in (*SIMPLE_TABLES, *KEYED_TABLES)}
    counts["_conflicts"] = sum(_count(svc, t, c, new) for t, c in KEYED_TABLES)
    return {k: v for k, v in counts.items() if v or k == "_conflicts"}


def _get_row(svc: Any, table: str, column: str, email: str) -> dict[str, Any] | None:
    res = svc.table(table).select("*").eq(column, email).limit(1).execute()
    rows = res.data or []
    return rows[0] if rows else None


def _move_artist_balance(svc: Any, old: str, new: str) -> int:
    """Move the wallet row. If the new address already has one, fold the old into it."""
    old_row = _get_row(svc, "artist_balances", "user_email", old)
    if not old_row:
        return 0
    new_row = _get_row(svc, "artist_balances", "user_email", new)
    if not new_row:
        svc.table("artist_balances").update({"user_email": new}).eq("user_email", old).execute()
        return 1
    # Merge the parts recompute_balance cannot re-derive.
    from decimal import Decimal

    merged = Decimal(str(new_row.get("total_withdrawn") or 0)) + Decimal(str(old_row.get("total_withdrawn") or 0))
    patch: dict[str, Any] = {"total_withdrawn": str(merged)}
    if "withdrawn_baseline" in new_row:  # migration 0022
        baselines = (new_row["withdrawn_baseline"], old_row.get("withdrawn_baseline"))
        # One side not derivable -> neither is the sum; fall back to total_withdrawn.
        patch["withdrawn_baseline"] = (
            None if None in baselines else str(sum(Decimal(str(b)) for b in baselines))
        )
    svc.table("artist_balances").update(patch).eq("user_email", new).execute()
    svc.table("artist_balances").delete().eq("user_email", old).execute()
    return 1


def _move_blog_credits(svc: Any, old: str, new: str) -> int:
    old_row = _get_row(svc, "blog_publish_credits", "user_email", old)
    if not old_row:
        return 0
    new_row = _get_row(svc, "blog_publish_credits", "user_email", new)
    if not new_row:
        svc.table("blog_publish_credits").update({"user_email": new}).eq("user_email", old).execute()
        return 1
    svc.table("blog_publish_credits").update(
        {
            "free_article_used": bool(new_row.get("free_article_used")) or bool(old_row.get("free_article_used")),
            "credits_remaining": int(new_row.get("credits_remaining") or 0) + int(old_row.get("credits_remaining") or 0),
        }
    ).eq("user_email", new).execute()
    svc.table("blog_publish_credits").delete().eq("user_email", old).execute()
    return 1


def _rename_simple(svc: Any, table: str, column: str, old: str, new: str) -> int:
    n = _count(svc, table, column, old)
    if n:
        svc.table(table).update({column: new}).eq(column, old).execute()
    return n


def rename_user_email(old_email: str, new_email: str) -> dict[str, int]:
    """Rewrite every email-keyed table from ``old_email`` to ``new_email``.

    Returns rows moved per table (zero-row tables omitted). On failure, undoes the
    steps already done and raises ``RenameError``. The keyed-table *merge* case
    (new address already had a row) is not undone by the rollback -- it is only
    possible when the new email previously belonged to something, and the preview
    surfaces ``_conflicts`` so the admin sees that before confirming.
    """
    old, new = norm_email(old_email), norm_email(new_email)
    if not old or not new or old == new:
        raise ValueError("Old and new email must be different, non-empty addresses.")

    svc = get_service_client()
    done: list[tuple[str, str]] = []
    moved: dict[str, int] = {}

    steps: list[tuple[str, Any]] = [
        (t, (lambda t=t, c=c: _rename_simple(svc, t, c, old, new))) for t, c in SIMPLE_TABLES
    ]
    steps.append(("artist_balances", lambda: _move_artist_balance(svc, old, new)))
    steps.append(("blog_publish_credits", lambda: _move_blog_credits(svc, old, new)))

    column_of = dict((*SIMPLE_TABLES, *KEYED_TABLES))
    for table, fn in steps:
        try:
            n = fn()
        except Exception as exc:
            _log.error("email rename %s -> %s failed at %s: %s", old, new, table, exc)
            rolled_back = _rollback(svc, done, column_of, old, new)
            raise RenameError(f"Failed while updating {table}: {exc}", table=table, rolled_back=rolled_back) from exc
        if n:
            moved[table] = n
            done.append((table, column_of[table]))
    return moved


def _rollback(svc: Any, done: list[tuple[str, str]], column_of: dict[str, str], old: str, new: str) -> bool:
    ok = True
    for table, column in reversed(done):
        try:
            svc.table(table).update({column: old}).eq(column, new).execute()
        except Exception as exc:
            ok = False
            _log.error("email rename rollback failed for %s (%s -> %s): %s", table, new, old, exc)
    return ok
