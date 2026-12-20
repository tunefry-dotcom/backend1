"""Live plan prices + scheduled offer events (admin "Plans & Offers").

``plans.py`` stays pure data; this module is the I/O layer on top of it. The
database (``plan_pricing`` + ``pricing_offers``, migration 0019) is the single
source of truth for what a plan costs *right now*, read by:

- the Razorpay order amount and verify-payment check (``payment.py``),
- ``GET /billing/plans`` (what every pricing surface displays),

so the price shown and the price charged cannot drift apart.

Resilience rules (money path):
- Reads never raise. A DB error or a missing table serves the last good
  snapshot, or, before any good read, the prices hardcoded in ``plans.py`` with
  no offer. Pricing pages must survive a Supabase hiccup.
- Rows are cached for ``_TTL`` seconds, but the offer *window* is evaluated
  against the clock on every call, so a scheduled offer starts and ends on time
  regardless of cache age.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any, Optional

from app.core.supabase_client import get_service_client
from app.modules.billing.plans import PLAN_SPECS, Plan

_log = logging.getLogger(__name__)

_TTL = 60.0  # seconds a successful read is reused
_RETRY_AFTER = 10.0  # seconds before retrying after a failed read

_PLAN_KEYS = {p.value for p in Plan}
_PAID_KEYS = {p.value for p in Plan if p is not Plan.FREE}


# --- Pure helpers (no I/O) ----------------------------------------------------


def default_list_prices() -> dict[str, int]:
    """Hardcoded fallback prices from the catalogue in plans.py."""
    return {p.value: spec.price_inr for p, spec in PLAN_SPECS.items()}


def parse_dt(value: Any) -> datetime:
    """Parse an ISO-8601 string (or datetime) into an aware UTC datetime.

    Naive values are rejected: an offer window without a timezone is ambiguous
    (server UTC vs the admin's IST) and this controls what customers pay.
    """
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError("datetime must include a timezone offset")
    return dt.astimezone(timezone.utc)


def merge_list_prices(rows: list[dict]) -> dict[str, int]:
    """Defaults overlaid with the stored ``plan_pricing`` rows. Free stays 0."""
    prices = default_list_prices()
    for row in rows or []:
        key = row.get("plan")
        try:
            price = int(row.get("price_inr"))
        except (TypeError, ValueError):
            continue
        if key in _PAID_KEYS and price >= 0:
            prices[key] = price
    prices[Plan.FREE.value] = 0
    return prices


def pick_active_offer(rows: list[dict], now: datetime) -> Optional[dict]:
    """The enabled event whose window covers ``now``; latest start wins a tie."""
    live: list[tuple[datetime, dict]] = []
    for row in rows or []:
        if not row.get("enabled", True):
            continue
        try:
            starts, ends = parse_dt(row["starts_at"]), parse_dt(row["ends_at"])
        except (KeyError, ValueError, TypeError):
            continue
        if starts <= now < ends:
            live.append((starts, row))
    if not live:
        return None
    return max(live, key=lambda t: t[0])[1]


def validate_offer(
    prices: dict[str, Any],
    list_prices: dict[str, int],
    starts_at: Any,
    ends_at: Any,
) -> tuple[dict[str, int], datetime, datetime]:
    """Check an event before it is stored; returns cleaned ``(prices, start, end)``.

    Blank/None offer prices are dropped (that plan is not discounted). Raises
    ``ValueError`` with an admin-readable message on any problem.
    """
    starts, ends = parse_dt(starts_at), parse_dt(ends_at)
    if ends <= starts:
        raise ValueError("End must be after start.")

    cleaned: dict[str, int] = {}
    for key, raw in (prices or {}).items():
        if raw is None or raw == "":
            continue
        if key == Plan.FREE.value:
            raise ValueError("The Free plan cannot be discounted.")
        if key not in _PAID_KEYS:
            raise ValueError(f"Unknown plan: {key}")
        try:
            offer = int(raw)
        except (TypeError, ValueError):
            raise ValueError(f"Offer price for {key} must be a whole number of rupees.") from None
        if offer < 1:
            raise ValueError(f"Offer price for {key} must be at least ₹1.")
        if offer >= list_prices[key]:
            raise ValueError(
                f"Offer price for {key} (₹{offer}) must be below its main price (₹{list_prices[key]})."
            )
        cleaned[key] = offer

    if not cleaned:
        raise ValueError("Set an offer price for at least one plan.")
    return cleaned, starts, ends


def validate_list_prices(prices: dict[str, Any]) -> dict[str, int]:
    """Check an edit of the main prices; Free is fixed at 0."""
    cleaned: dict[str, int] = {}
    for key, raw in (prices or {}).items():
        if key == Plan.FREE.value:
            raise ValueError("The Free plan price is fixed at ₹0.")
        if key not in _PAID_KEYS:
            raise ValueError(f"Unknown plan: {key}")
        try:
            price = int(raw)
        except (TypeError, ValueError):
            raise ValueError(f"Price for {key} must be a whole number of rupees.") from None
        if price < 1:
            raise ValueError(f"Price for {key} must be at least ₹1.")
        cleaned[key] = price
    if not cleaned:
        raise ValueError("No prices given.")
    return cleaned


FEAT_MARKS = ("green", "orange", "faded", "cross")
_MAX_FEATS = 40
_MAX_FEAT_TEXT = 120


def validate_feats(items: Any) -> list[dict[str, str]]:
    """Check an edited feature-point list for one plan; returns the cleaned list.

    Each point is ``{"ck": <mark>, "text": <label>}``. An empty list is allowed: it
    clears the override so the plan goes back to its shipped list.
    """
    if items is None:
        return []
    if not isinstance(items, list):
        raise ValueError("Feature points must be a list.")
    if len(items) > _MAX_FEATS:
        raise ValueError(f"At most {_MAX_FEATS} feature points per plan.")
    cleaned: list[dict[str, str]] = []
    for i, raw in enumerate(items, start=1):
        if not isinstance(raw, dict):
            raise ValueError(f"Point {i} is malformed.")
        mark = str(raw.get("ck", "")).strip()
        text = str(raw.get("text", "")).strip()
        if mark not in FEAT_MARKS:
            raise ValueError(f"Point {i}: mark must be one of {', '.join(FEAT_MARKS)}.")
        if not text:
            raise ValueError(f"Point {i} is empty. Fill it in or delete it.")
        if len(text) > _MAX_FEAT_TEXT:
            raise ValueError(f"Point {i} is too long (max {_MAX_FEAT_TEXT} characters).")
        cleaned.append({"ck": mark, "text": text})
    return cleaned


def _is_missing_column(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "pgrst204" in msg or ("column" in msg and ("does not exist" in msg or "could not find" in msg))


def effective_price(list_price: int, offer_prices: Optional[dict], plan_key: str) -> int:
    """Price charged for one plan under ``offer_prices`` (list price if none/invalid)."""
    if not offer_prices or list_price <= 0:
        return list_price
    try:
        offer = int(offer_prices.get(plan_key))
    except (TypeError, ValueError):
        return list_price
    return offer if 0 < offer < list_price else list_price


def pct_off(list_price: int, price: int) -> int:
    if list_price <= 0 or price >= list_price:
        return 0
    return round((list_price - price) * 100 / list_price)


# --- Cached reads ---------------------------------------------------------------

_cache: dict[str, Any] = {"at": 0.0, "ttl": 0.0, "plans": None, "offers": None}


def invalidate() -> None:
    """Drop the cache (call after every admin write)."""
    _cache.update(at=0.0, ttl=0.0)


def _select_plan_rows(svc: Any, columns: str) -> list[dict]:
    """plan_pricing rows. If ``feats`` is requested but migration 0021 has not been
    run, retry without it so prices keep working (feature lists just stay shipped)."""
    try:
        return svc.table("plan_pricing").select(columns).execute().data or []
    except Exception as exc:  # noqa: BLE001
        if "feats" not in columns or not _is_missing_column(exc):
            raise
        plain = ",".join(c for c in columns.split(",") if c != "feats")
        return svc.table("plan_pricing").select(plain).execute().data or []


def _rows() -> tuple[list[dict], list[dict]]:
    """``(plan_pricing rows, pricing_offers rows)``, cached; never raises."""
    now = time.monotonic()
    if _cache["plans"] is not None and now - _cache["at"] < _cache["ttl"]:
        return _cache["plans"], _cache["offers"]
    try:
        svc = get_service_client()
        plans = _select_plan_rows(svc, "plan,price_inr,feats")
        offers = svc.table("pricing_offers").select("*").execute().data or []
        _cache.update(at=now, ttl=_TTL, plans=plans, offers=offers)
    except Exception as exc:  # missing table, network, anything — keep serving
        _log.warning("pricing read failed, serving %s: %s",
                     "last good snapshot" if _cache["plans"] is not None else "built-in prices", exc)
        if _cache["plans"] is None:
            _cache.update(plans=[], offers=[])
        _cache.update(at=now, ttl=_RETRY_AFTER)
    return _cache["plans"], _cache["offers"]


def feats_for(plan: Plan) -> Optional[list[dict]]:
    """The admin-saved feature points for ``plan``, or None to use the shipped list."""
    plans, _ = _rows()
    for row in plans:
        if row.get("plan") == plan.value:
            feats = row.get("feats")
            return feats if isinstance(feats, list) and feats else None
    return None


def current_offer(now: Optional[datetime] = None) -> Optional[dict]:
    _, offers = _rows()
    return pick_active_offer(offers, now or datetime.now(timezone.utc))


def list_price_inr(plan: Plan) -> int:
    plans, _ = _rows()
    return merge_list_prices(plans)[plan.value]


def offer_price_inr(plan: Plan) -> int:
    """Whole rupees actually charged for ``plan`` right now."""
    plans, offers = _rows()
    list_price = merge_list_prices(plans)[plan.value]
    offer = pick_active_offer(offers, datetime.now(timezone.utc))
    return effective_price(list_price, (offer or {}).get("prices"), plan.value)


def offer_pct(plan: Plan) -> int:
    return pct_off(list_price_inr(plan), offer_price_inr(plan))


def offer_label(plan: Plan) -> Optional[str]:
    """Badge text while ``plan`` is genuinely discounted, else None."""
    if offer_pct(plan) <= 0:
        return None
    offer = current_offer() or {}
    return offer.get("label") or offer.get("name") or "Special offer"


def offer_ends_at(plan: Plan) -> Optional[str]:
    if offer_pct(plan) <= 0:
        return None
    ends = (current_offer() or {}).get("ends_at")
    return parse_dt(ends).isoformat() if ends else None


# --- Admin reads / writes (raise on DB errors; the router maps them to 502) ------


def _event_status(row: dict, now: datetime) -> str:
    if not row.get("enabled", True):
        return "off"
    starts, ends = parse_dt(row["starts_at"]), parse_dt(row["ends_at"])
    if now < starts:
        return "scheduled"
    if now >= ends:
        return "ended"
    return "live"


def admin_snapshot() -> dict:
    """Everything the admin screen needs, read fresh (bypasses the cache)."""
    svc = get_service_client()
    plan_rows = _select_plan_rows(svc, "plan,price_inr,updated_at,feats")
    offers = svc.table("pricing_offers").select("*").order("starts_at", desc=True).execute().data or []
    list_prices = merge_list_prices(plan_rows)
    now = datetime.now(timezone.utc)
    active = pick_active_offer(offers, now)
    active_prices = (active or {}).get("prices")
    updated = {r["plan"]: r.get("updated_at") for r in plan_rows}
    feats = {r["plan"]: r.get("feats") for r in plan_rows}

    plans = []
    for p in sorted(Plan, key=lambda x: list(PLAN_SPECS).index(x)):
        lp = list_prices[p.value]
        price = effective_price(lp, active_prices, p.value)
        plans.append({
            "plan": p.value,
            "name": PLAN_SPECS[p].name,
            "price_inr": lp,
            "offer_price_inr": price,
            "offer_pct": pct_off(lp, price),
            "updated_at": updated.get(p.value),
            "feats": feats.get(p.value),
        })
    events = [{**row, "status": _event_status(row, now)} for row in offers]
    return {"plans": plans, "offers": events, "active_offer_id": (active or {}).get("id")}


def set_list_prices(prices: dict[str, int]) -> None:
    now = datetime.now(timezone.utc).isoformat()
    rows = [{"plan": k, "price_inr": v, "updated_at": now} for k, v in prices.items()]
    get_service_client().table("plan_pricing").upsert(rows, on_conflict="plan").execute()
    invalidate()


def set_feats(plan: str, items: list[dict[str, str]]) -> None:
    """Save (or, with an empty list, clear) one plan's feature points.

    An existing row only has ``feats`` updated (its price is untouched). A plan with no
    stored row is inserted at the shipped list price, so a feats-only save can never
    create a plan priced at zero.
    """
    now = datetime.now(timezone.utc).isoformat()
    svc = get_service_client()
    row = {"plan": plan, "feats": items or None, "updated_at": now}
    existing = svc.table("plan_pricing").select("plan").eq("plan", plan).limit(1).execute().data
    if existing:
        svc.table("plan_pricing").update({"feats": row["feats"], "updated_at": now}).eq("plan", plan).execute()
    else:
        row["price_inr"] = default_list_prices()[plan]
        svc.table("plan_pricing").insert(row).execute()
    invalidate()


def current_list_prices_fresh() -> dict[str, int]:
    rows = get_service_client().table("plan_pricing").select("plan,price_inr").execute().data or []
    return merge_list_prices(rows)


def create_offer(*, name: str, label: Optional[str], enabled: bool,
                 prices: dict[str, int], starts: datetime, ends: datetime) -> dict:
    row = {
        "name": name, "label": label, "enabled": enabled, "prices": prices,
        "starts_at": starts.isoformat(), "ends_at": ends.isoformat(),
    }
    res = get_service_client().table("pricing_offers").insert(row).execute()
    invalidate()
    return (res.data or [row])[0]


def get_offer(offer_id: str) -> Optional[dict]:
    res = get_service_client().table("pricing_offers").select("*").eq("id", offer_id).limit(1).execute()
    return (res.data or [None])[0]


def update_offer(offer_id: str, fields: dict) -> Optional[dict]:
    fields = {**fields, "updated_at": datetime.now(timezone.utc).isoformat()}
    res = get_service_client().table("pricing_offers").update(fields).eq("id", offer_id).execute()
    invalidate()
    return (res.data or [None])[0]


def delete_offer(offer_id: str) -> None:
    get_service_client().table("pricing_offers").delete().eq("id", offer_id).execute()
    invalidate()
