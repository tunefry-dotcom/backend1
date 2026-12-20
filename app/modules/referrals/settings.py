"""Admin-editable referral commission percentage.

Same resilience contract as ``billing/pricing.py`` (this sits on the money path):

- Reads never raise. A DB error or a missing table serves the last good value,
  or, before any good read, the original 10%.
- A successful read is cached for ``_TTL`` seconds; ``set_commission_pct``
  refreshes the cache immediately so the admin sees their change at once.
"""

from __future__ import annotations

import logging
import time
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from app.core.supabase_client import get_service_client

_log = logging.getLogger(__name__)

_TABLE = "referral_settings"
DEFAULT_PCT = Decimal("10")
MAX_PCT = Decimal("100")
_TTL = 60.0
_RETRY_AFTER = 10.0

_cache: dict[str, Any] = {"pct": None, "at": 0.0, "retry_at": 0.0}


def parse_pct(value: Any) -> Decimal:
    """Validate an admin-supplied percentage; raises ``ValueError`` with a readable message."""
    try:
        pct = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError):
        raise ValueError("Commission must be a number.") from None
    if not pct.is_finite():
        raise ValueError("Commission must be a number.")
    if pct < 0 or pct > MAX_PCT:
        raise ValueError("Commission must be between 0 and 100.")
    return pct.quantize(Decimal("0.01"))


def _fetch() -> Optional[Decimal]:
    res = (
        get_service_client()
        .table(_TABLE)
        .select("commission_pct")
        .eq("id", 1)
        .limit(1)
        .execute()
    )
    rows = res.data or []
    if not rows:
        return DEFAULT_PCT
    return parse_pct(rows[0]["commission_pct"])


def commission_pct() -> Decimal:
    """The current commission as a whole-number percent (10 == 10%)."""
    now = time.monotonic()
    if _cache["pct"] is not None and now - _cache["at"] < _TTL:
        return _cache["pct"]
    if now < _cache["retry_at"]:
        return _cache["pct"] if _cache["pct"] is not None else DEFAULT_PCT
    try:
        pct = _fetch()
        _cache.update(pct=pct, at=now, retry_at=0.0)
        return pct
    except Exception as exc:
        _log.warning("referral settings read failed, using last known value: %s", exc)
        _cache["retry_at"] = now + _RETRY_AFTER
        return _cache["pct"] if _cache["pct"] is not None else DEFAULT_PCT


def commission_rate() -> Decimal:
    """The commission as a multiplier (0.10 for 10%)."""
    return commission_pct() / Decimal(100)


def set_commission_pct(value: Any) -> Decimal:
    """Persist a new percentage (admin). Raises ``ValueError`` on bad input, and the
    underlying DB error on write failure so the admin sees it instead of a silent no-op."""
    pct = parse_pct(value)
    get_service_client().table(_TABLE).upsert(
        {"id": 1, "commission_pct": str(pct), "updated_at": _now_iso()}, on_conflict="id"
    ).execute()
    _cache.update(pct=pct, at=time.monotonic(), retry_at=0.0)
    return pct


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def reset_cache() -> None:
    """Test hook."""
    _cache.update(pct=None, at=0.0, retry_at=0.0)
