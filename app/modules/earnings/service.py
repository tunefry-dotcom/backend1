"""Earnings + withdrawal persistence and aggregation.

Reads the earnings tables from migration 0008 (song_stats, artist_balances,
withdrawal_requests) via the service-role client. Money is stored at full
precision (NUMERIC(20,10)); API responses round to 2 dp for display.

Balances are pre-rolled by ``migration/ingest_streams.py`` — these helpers never
run a live SUM over raw streams, only over a single artist's own rows.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from app.core.supabase_client import get_service_client
from app.modules.earnings.matching import match_titles

_log = logging.getLogger(__name__)

MIN_WITHDRAWAL = Decimal("1500")

# Chronological order for the monthly trend (legacy Month is a name string).
_MONTH_ORDER = {
    m: i for i, m in enumerate(
        ["January", "February", "March", "April", "May", "June", "July",
         "August", "September", "October", "November", "December"], start=1)
}


def _dec(v: Any) -> Decimal:
    try:
        return Decimal(str(v)) if v is not None else Decimal("0")
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _money(d: Decimal) -> float:
    """Round a Decimal to 2 dp for JSON display."""
    return float(d.quantize(Decimal("0.01")))


def _fetch_song_stats(email: str) -> list[dict[str, Any]]:
    """All song_stats rows for one artist (paginated; a single artist is small)."""
    svc = get_service_client()
    rows: list[dict[str, Any]] = []
    start = 0
    while True:
        resp = (
            svc.table("song_stats")
            .select("submission_id,song_title,artist_name,platform,platform_group,"
                    "period_month,period_year,streams,revenue")
            .eq("user_email", email)
            .order("id")  # stable pages: without it rows can repeat or go missing
            .range(start, start + 999)
            .execute()
        )
        batch = resp.data or []
        rows.extend(batch)
        if len(batch) < 1000:
            break
        start += 1000
    return rows


def _is_missing_table(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "pgrst205" in msg or "does not exist" in msg or "schema cache" in msg


def _sum_referral_earnings(svc: Any, email: str) -> Decimal:
    """Sum public.referral_earnings for this email (0 if the table doesn't exist yet).

    Any other error is raised: reading "failed" as "none" would save a wrong balance.
    """
    try:
        res = (
            svc.table("referral_earnings")
            .select("amount")
            .eq("referrer_email", email)
            .execute()
        )
        return sum((_dec(r["amount"]) for r in (res.data or [])), Decimal("0"))
    except Exception as exc:
        if not _is_missing_table(exc):
            raise
        return Decimal("0")


def _sum_balance_adjustments(svc: Any, email: str) -> Decimal:
    """Sum public.balance_adjustments for this email (0 if the table doesn't exist yet).

    Signed ledger: positive rows are admin credits, negative rows are admin
    debits — same immutable-audit-row model as referral_earnings above.
    Raises on any error other than a missing table, for the same reason.
    """
    try:
        res = (
            svc.table("balance_adjustments")
            .select("amount")
            .eq("user_email", email)
            .execute()
        )
        return sum((_dec(r["amount"]) for r in (res.data or [])), Decimal("0"))
    except Exception as exc:
        if not _is_missing_table(exc):
            raise
        return Decimal("0")


def compute_balance(email: str, *, extra_earned: Decimal = Decimal("0")) -> dict[str, Decimal]:
    """Work out an artist's balance from the ledgers, without writing it.

    Sums total_earned from all song_stats rows plus any referral commissions
    credited to this email (migration 0010) plus any manual admin balance
    adjustments (migration 0012) plus ``extra_earned`` (what-if amount for the
    import preview), then subtracts withdrawn and pending requests.

    total_withdrawn = withdrawn_baseline (migration 0022) + Σ(paid requests),
    derived every time so a missed step at mark-paid time cannot hand paid money
    back. Where the baseline is NULL or the column is missing, the stored
    total_withdrawn is used and add_to_total_withdrawn() must keep it current.
    """
    svc = get_service_client()

    rows: list[dict[str, Any]] = []
    start = 0
    while True:
        batch = (
            svc.table("song_stats")
            .select("revenue")
            .eq("user_email", email)
            .order("id")
            .range(start, start + 999)
            .execute()
        )
        data = batch.data or []
        rows.extend(data)
        if len(data) < 1000:
            break
        start += 1000

    total_earned = (
        sum((_dec(r["revenue"]) for r in rows), Decimal("0"))
        + _sum_referral_earnings(svc, email)
        + _sum_balance_adjustments(svc, email)
        + extra_earned
    )

    # NOT .maybe_single() — PostgREST returns 406 (not 200-with-empty-body) for
    # zero matching rows under the singular Accept header, which the client
    # library raises as an APIError. A brand-new artist_balances row (e.g. a
    # referrer with no prior song earnings) hits this every time. Plain
    # select + manual first-element check (same pattern as get_balance() above)
    # never raises on zero rows.
    bal_res = (
        svc.table("artist_balances")
        .select("*")  # not by name: withdrawn_baseline may not exist yet
        .eq("user_email", email)
        .limit(1)
        .execute()
    )
    bal_row = (bal_res.data or [{}])[0]

    # One read for both statuses, so a request being marked paid right now is
    # seen as either pending or paid, never as neither.
    requests = (
        svc.table("withdrawal_requests")
        .select("amount,status")
        .eq("user_email", email)
        .execute()
    ).data or []

    def _requested(status: str) -> Decimal:
        return sum((_dec(r["amount"]) for r in requests if r.get("status") == status), Decimal("0"))

    baseline = bal_row.get("withdrawn_baseline")
    total_withdrawn = (_dec(bal_row.get("total_withdrawn")) if baseline is None
                       else _dec(baseline) + _requested("paid"))
    available = max(Decimal("0"), total_earned - total_withdrawn - _requested("pending"))
    return {"total_earned": total_earned, "total_withdrawn": total_withdrawn,
            "available_balance": available}


def recompute_balance(email: str) -> dict[str, Any]:
    """Recalculate and save artist_balances after any earnings or payout change."""
    figures = compute_balance(email)
    svc = get_service_client()

    svc.table("artist_balances").upsert(
        {
            "user_email": email,
            **{k: str(v) for k, v in figures.items()},
            "last_updated": datetime.now(timezone.utc).isoformat(),
        },
        on_conflict="user_email",
    ).execute()

    return {k: _money(v) for k, v in figures.items()}


def keep_paid_amount_withdrawn(email: str, amount: Decimal) -> None:
    """Call before deleting a PAID request: moves its amount into the baseline.

    Withdrawn is summed from the paid requests, so deleting one would otherwise
    hand that money back. No-op without a baseline (the stored total keeps it).
    """
    svc = get_service_client()
    res = svc.table("artist_balances").select("*").eq("user_email", email).limit(1).execute()
    baseline = (res.data or [{}])[0].get("withdrawn_baseline")
    if baseline is not None:
        svc.table("artist_balances").update(
            {"withdrawn_baseline": str(_dec(baseline) + amount)}
        ).eq("user_email", email).execute()


def add_to_total_withdrawn(email: str, amount: Decimal) -> None:
    """Count a just-paid withdrawal in artist_balances.total_withdrawn.

    Only for wallets without a withdrawn_baseline; the others derive it.
    """
    svc = get_service_client()
    res = (svc.table("artist_balances").select("*")
           .eq("user_email", email).limit(1).execute())
    rows = res.data or []
    if rows and rows[0].get("withdrawn_baseline") is not None:
        return
    current = _dec(rows[0].get("total_withdrawn")) if rows else Decimal("0")
    new_total = str(current + amount)
    now = datetime.now(timezone.utc).isoformat()
    if rows:
        svc.table("artist_balances").update(
            {"total_withdrawn": new_total, "last_updated": now}
        ).eq("user_email", email).execute()
    else:
        svc.table("artist_balances").upsert(
            {"user_email": email, "total_withdrawn": new_total, "last_updated": now},
            on_conflict="user_email",
        ).execute()


def get_balance(email: str) -> dict[str, Any]:
    """Return the artist's balance row (defaults to zeros if none / table absent)."""
    default = {"total_earned": Decimal("0"), "total_withdrawn": Decimal("0"),
               "available_balance": Decimal("0")}
    try:
        svc = get_service_client()
        res = (svc.table("artist_balances").select("*")
               .eq("user_email", email).limit(1).execute())
        row = (res.data or [None])[0]
    except Exception:
        row = None
    if row:
        default = {
            "total_earned": _dec(row.get("total_earned")),
            "total_withdrawn": _dec(row.get("total_withdrawn")),
            "available_balance": _dec(row.get("available_balance")),
        }
    avail = default["available_balance"]
    return {
        "total_earned": _money(default["total_earned"]),
        "total_withdrawn": _money(default["total_withdrawn"]),
        "available_balance": _money(avail),
        "min_withdrawal": float(MIN_WITHDRAWAL),
        "eligible": avail >= MIN_WITHDRAWAL,
    }


def _period_index(r: dict[str, Any]) -> Optional[int]:
    """Absolute month number (year*12 + month-1) for a song_stats row, or None."""
    m = _MONTH_ORDER.get(r.get("period_month") or "")
    y = r.get("period_year")
    if not m or not y:
        return None
    return int(y) * 12 + (m - 1)


def _window(rows: list[dict[str, Any]], months: int) -> tuple[list[dict[str, Any]], Optional[dict[str, Any]]]:
    """Rows inside the trailing ``months``-month window + the resolved period.

    The window ends at the artist's LATEST month with data (not today's date):
    data lands months after the fact, so "last 3 months" anchored to today would
    usually be empty. Rows with an unparseable period are dropped from a
    filtered view (they can't be placed in a window).
    """
    idx = [i for i in (_period_index(r) for r in rows) if i is not None]
    if not idx:
        return [], None
    end = max(idx)
    start = end - months + 1
    kept = [r for r in rows if (i := _period_index(r)) is not None and start <= i <= end]

    def _ym(i: int) -> dict[str, Any]:
        names = sorted(_MONTH_ORDER, key=_MONTH_ORDER.get)
        return {"month": names[i % 12], "year": i // 12}

    first = min((i for r in kept if (i := _period_index(r)) is not None), default=end)
    return kept, {"months": months, "from": _ym(first), "to": _ym(end)}


def get_earnings_summary(email: str, months: Optional[int] = None) -> dict[str, Any]:
    """Totals + per-song rollup for the Stats page.

    ``months`` (optional) restricts every figure to the trailing N months ending
    at the artist's latest month with data; the response then carries ``period``.
    A filtered ``total_revenue`` is song royalties only — referral bonuses have
    no month, so they are folded in for the all-time view only.
    """
    try:
        rows = _fetch_song_stats(email)
    except Exception:
        rows = []
    period: Optional[dict[str, Any]] = None
    if months:
        rows, period = _window(rows, months)

    songs: dict[tuple, dict] = {}
    total_streams = 0
    total_revenue = Decimal("0")
    by_month: dict[tuple, dict] = {}
    by_platform: dict[str, dict] = {}
    for r in rows:
        streams = int(r.get("streams") or 0)
        revenue = _dec(r.get("revenue"))
        total_streams += streams
        total_revenue += revenue

        key = (r.get("submission_id"), r.get("song_title"))
        s = songs.get(key)
        if s is None:
            s = {
                "submission_id": r.get("submission_id"),
                "song_title": r.get("song_title"),
                "artist_name": r.get("artist_name"),
                "streams": 0,
                "revenue": Decimal("0"),
                "_by_platform": defaultdict(int),
            }
            songs[key] = s
        s["streams"] += streams
        s["revenue"] += revenue
        s["_by_platform"][r.get("platform_group") or "Other"] += streams

        mk = (r.get("period_year") or 0, r.get("period_month") or "")
        mo = by_month.setdefault(mk, {
            "month": r.get("period_month"), "year": r.get("period_year"),
            "streams": 0, "revenue": Decimal("0"),
        })
        mo["streams"] += streams
        mo["revenue"] += revenue

        g = r.get("platform_group") or "Other"
        pg = by_platform.setdefault(g, {"platform_group": g, "streams": 0, "revenue": Decimal("0")})
        pg["streams"] += streams
        pg["revenue"] += revenue

    song_list = []
    for s in songs.values():
        top = max(s["_by_platform"].items(), key=lambda kv: kv[1])[0] if s["_by_platform"] else None
        song_list.append({
            "submission_id": s["submission_id"],
            "song_title": s["song_title"],
            "artist_name": s["artist_name"],
            "streams": s["streams"],
            "revenue": _money(s["revenue"]),
            "top_platform": top,
        })
    song_list.sort(key=lambda x: x["streams"], reverse=True)

    monthly = sorted(
        [{"month": m["month"], "year": m["year"],
          "streams": m["streams"], "revenue": _money(m["revenue"])}
         for m in by_month.values()],
        key=lambda x: (x["year"] or 0, _MONTH_ORDER.get(x["month"], 0)),
    )
    platforms = sorted(
        [{"platform_group": g["platform_group"], "streams": g["streams"],
          "revenue": _money(g["revenue"])}
         for g in by_platform.values()],
        key=lambda x: x["streams"], reverse=True,
    )

    # Fold in referral commissions so this headline figure stays consistent
    # with artist_balances.total_earned (which already includes them via
    # recompute_balance) — otherwise available_balance and total_revenue
    # would disagree on the same dashboard.
    if not months:
        try:
            total_revenue += _sum_referral_earnings(get_service_client(), email)
        except Exception as exc:  # display only: show the page without it
            _log.warning("referral earnings unavailable for the summary: %s", exc)

    balance = get_balance(email)
    return {
        "total_streams": total_streams,
        "total_revenue": _money(total_revenue),
        "available_balance": balance["available_balance"],
        "monthly": monthly,
        "platforms": platforms,
        "songs": song_list,
        "period": period,
    }


_RELEASE_TYPES = ("new_song", "transfer_song", "new_album", "transfer_album")


def _fetch_releases(email: str) -> list[dict[str, Any]]:
    """This artist's song/album submissions (one artist's set is small)."""
    try:
        resp = (
            get_service_client().table("submissions")
            .select("id,submission_type,status,data")
            .eq("user_email", email)
            .in_("submission_type", list(_RELEASE_TYPES))
            .execute()
        )
        return resp.data or []
    except Exception:
        return []


def _title_bindings(rows: list[dict[str, Any]], releases: list[dict[str, Any]]) -> dict[str, str]:
    """song_stats title -> submission_id for rows that carry no submission_id.

    ``song_stats.submission_id`` is NULL on ~97% of rows, so releases are tied
    to stats by title (see ``matching``). A title that already has explicit
    ids on some rows keeps that id; the matcher only sees the rest and never
    claims a release that is already explicitly attributed.
    """
    explicit: dict[str, set[str]] = defaultdict(set)
    loose: set[str] = set()
    for r in rows:
        title = r.get("song_title") or ""
        if r.get("submission_id"):
            explicit[title].add(str(r["submission_id"]))
        elif title:
            loose.add(title)

    bindings: dict[str, str] = {}
    claimed: set[str] = set()
    for title, ids in explicit.items():
        if len(ids) == 1:
            sid = next(iter(ids))
            bindings[title] = sid
        claimed |= ids

    pending = [t for t in loose if t not in bindings]
    pool = [s for s in releases if str(s.get("id")) not in claimed]
    matched, _ = match_titles(pending, pool)
    bindings.update(matched)
    return bindings


def _row_release(r: dict[str, Any], bindings: dict[str, str]) -> Optional[str]:
    sid = r.get("submission_id")
    if sid:
        return str(sid)
    return bindings.get(r.get("song_title") or "")


def _aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Platform-group + monthly rollup and totals for a set of song_stats rows."""
    by_group: dict[str, dict] = {}
    by_month: dict[tuple, dict] = {}
    by_title: dict[str, int] = defaultdict(int)
    total_streams = 0
    total_revenue = Decimal("0")
    for r in rows:
        streams = int(r.get("streams") or 0)
        revenue = _dec(r.get("revenue"))
        total_streams += streams
        total_revenue += revenue
        by_title[r.get("song_title") or ""] += streams

        g = r.get("platform_group") or "Other"
        grp = by_group.setdefault(g, {"platform_group": g, "streams": 0, "revenue": Decimal("0")})
        grp["streams"] += streams
        grp["revenue"] += revenue

        mk = (r.get("period_year") or 0, r.get("period_month") or "")
        mo = by_month.setdefault(mk, {
            "month": r.get("period_month"), "year": r.get("period_year"),
            "streams": 0, "revenue": Decimal("0")})
        mo["streams"] += streams
        mo["revenue"] += revenue

    platforms = sorted(
        ({"platform_group": g["platform_group"], "streams": g["streams"],
          "revenue": _money(g["revenue"])} for g in by_group.values()),
        key=lambda x: x["streams"], reverse=True)
    monthly = sorted(
        ({"month": m["month"], "year": m["year"], "streams": m["streams"],
          "revenue": _money(m["revenue"])} for m in by_month.values()),
        key=lambda x: (x["year"] or 0, _MONTH_ORDER.get(x["month"], 0)))
    titles = [t for t, _ in sorted(by_title.items(), key=lambda kv: kv[1], reverse=True) if t]
    return {
        "platforms": platforms, "monthly": monthly,
        "total_streams": total_streams, "total_revenue": _money(total_revenue),
        "matched_titles": titles,
    }


def _release_title(release: Optional[dict[str, Any]]) -> Optional[str]:
    data = (release or {}).get("data") or {}
    return data.get("song_title") or data.get("album_name") or None


def get_release_rollups(email: str) -> dict[str, Any]:
    """Per-release streams/revenue in ONE pass, for the Releases table.

    Stats whose title can't be tied to a release are reported separately as
    ``unmatched_*`` so matched + unmatched always equals the artist's total.
    """
    try:
        rows = _fetch_song_stats(email)
    except Exception:
        rows = []
    bindings = _title_bindings(rows, _fetch_releases(email))

    per: dict[str, dict] = {}
    un_streams = 0
    un_revenue = Decimal("0")
    for r in rows:
        streams = int(r.get("streams") or 0)
        revenue = _dec(r.get("revenue"))
        sid = _row_release(r, bindings)
        if sid is None:
            un_streams += streams
            un_revenue += revenue
            continue
        acc = per.setdefault(sid, {"submission_id": sid, "streams": 0, "revenue": Decimal("0")})
        acc["streams"] += streams
        acc["revenue"] += revenue

    return {
        "releases": [
            {"submission_id": a["submission_id"], "streams": a["streams"],
             "revenue": _money(a["revenue"])} for a in per.values()
        ],
        "unmatched_streams": un_streams,
        "unmatched_revenue": _money(un_revenue),
    }


def get_song_detail(email: str, submission_id: str) -> dict[str, Any]:
    """Platform breakdown + monthly trend for one release.

    Rows are tied to the release by explicit ``submission_id`` or, failing
    that, by title (see ``_title_bindings``). ``reason`` tells the UI why a
    page is empty: ``not_live`` (release not approved yet) vs ``no_match``
    (live, but no stats attributed to it).
    """
    try:
        rows = _fetch_song_stats(email)
    except Exception:
        rows = []
    releases = _fetch_releases(email)
    bindings = _title_bindings(rows, releases)
    sid = str(submission_id)
    mine = [r for r in rows if _row_release(r, bindings) == sid]
    release = next((s for s in releases if str(s.get("id")) == sid), None)

    agg = _aggregate(mine)
    if mine:
        reason = "ok"
    elif release is not None and release.get("status") != "approved":
        reason = "not_live"
    else:
        reason = "no_match"
    return {
        "song_title": (agg["matched_titles"][0] if agg["matched_titles"] else _release_title(release)),
        "reason": reason,
        **agg,
    }


def get_track_detail(email: str, song_title: str) -> dict[str, Any]:
    """Same shape as ``get_song_detail`` but keyed on the exact stats title.

    For Your Tracks rows that have no (or no resolvable) submission.
    """
    try:
        rows = _fetch_song_stats(email)
    except Exception:
        rows = []
    mine = [r for r in rows if (r.get("song_title") or "") == song_title]
    agg = _aggregate(mine)
    return {
        "song_title": song_title,
        "reason": "ok" if mine else "no_match",
        **agg,
    }


def list_my_withdrawals(email: str) -> list[dict[str, Any]]:
    """Merged, chronological payout history: real withdrawals + admin balance adjustments.

    Each item is tagged with a ``type`` discriminator ("withdrawal" or
    "adjustment") so the frontend can render both in one list without a
    second API call. Real withdrawal rows keep their exact original shape
    (only the added ``type``/``comment`` keys are new) — existing consumers
    reading amount/status/method/requested_at/processed_at are unaffected.
    """
    svc = get_service_client()
    items: list[dict[str, Any]] = []

    try:
        resp = (svc.table("withdrawal_requests")
                .select("id,amount,status,method,requested_at,processed_at,admin_note")
                .eq("user_email", email)
                .order("requested_at", desc=True).execute())
        for r in (resp.data or []):
            items.append({**r, "type": "withdrawal", "comment": r.get("admin_note")})
    except Exception:
        pass

    try:
        resp = (svc.table("balance_adjustments")
                .select("id,amount,comment,created_at")
                .eq("user_email", email)
                .order("created_at", desc=True).execute())
        for r in (resp.data or []):
            amount = _dec(r.get("amount"))
            items.append({
                "id": r.get("id"),
                "type": "adjustment",
                "amount": r.get("amount"),
                "status": "credit" if amount >= 0 else "debit",
                "method": "adjustment",
                "comment": r.get("comment"),
                "requested_at": r.get("created_at"),
                "processed_at": None,
            })
    except Exception:
        pass

    items.sort(key=lambda x: x.get("requested_at") or "", reverse=True)
    return items


class WithdrawalError(ValueError):
    """Raised when a withdrawal cannot be created (e.g. below the minimum)."""


def create_withdrawal(
    *, email: str, user_id: str, method: str,
    payout_details: dict[str, Any], snapshot: dict[str, Any],
) -> dict[str, Any]:
    """Insert a pending request for the FULL available balance, then zero it.

    The amount is re-read server-side from artist_balances (never trusted from
    the client) and must be >= MIN_WITHDRAWAL. Raises WithdrawalError otherwise.
    """
    svc = get_service_client()
    res0 = (svc.table("artist_balances").select("available_balance")
            .eq("user_email", email).limit(1).execute())
    amount = _dec((res0.data or [{}])[0].get("available_balance"))
    if amount < MIN_WITHDRAWAL:
        raise WithdrawalError(
            f"Available balance ₹{_money(amount)} is below the minimum "
            f"withdrawal of ₹{float(MIN_WITHDRAWAL)}.")

    row = {
        "user_id": user_id,
        "user_email": email,
        "amount": str(amount),
        "status": "pending",
        "method": method,
        "payout_details": payout_details,
        "snapshot": snapshot,
        "requested_at": datetime.now(timezone.utc).isoformat(),
    }
    res = svc.table("withdrawal_requests").insert(row).execute()
    created = (res.data or [row])[0]

    # Zero the available balance now that it is reserved by this request.
    svc.table("artist_balances").update(
        {"available_balance": "0", "last_updated": datetime.now(timezone.utc).isoformat()}
    ).eq("user_email", email).execute()
    return created
