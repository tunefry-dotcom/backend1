"""Server-side release quota for plans that cap releases (Single Song).

``PLAN_SPECS[...].max_releases`` was never enforced anywhere; the only guard was
a ``localStorage`` flag in the frontend, which any incognito window bypasses, so
a single ₹299 payment bought unlimited releases.

Design
------
- The quota is *counted*, not stored: release submissions made since the plan
  started (``subscriptions.started_at``). Buying again calls ``assign_plan``,
  which resets ``started_at`` and so resets the count — no extra column or
  migration, and a retried request cannot double-spend.
- It reads the raw subscription row, **not** ``effective_plan()``. Once the
  credit is consumed the row is flipped to ``status='expired'``, which makes the
  effective plan Free; going through ``effective_plan`` would then stop
  applying the rule and re-open the loophole.
- ``single-song`` (1 release) and ``free`` (10 releases) are enforced. A
  lapsed/cancelled paid plan resolves to Free, so it is held to the Free cap too.
- Free counts LIFETIME releases, not "since started_at": choosing Free again
  (``select-free`` -> ``assign_plan``) resets ``started_at``, which would otherwise
  hand a used-up user ten more releases.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from fastapi import HTTPException, status

from app.core.supabase_client import get_service_client
from app.modules.auth.dependencies import CurrentUser
from app.modules.billing.plans import Plan, coerce_plan, get_spec
from app.modules.billing.service import effective_plan

_log = logging.getLogger(__name__)

RELEASE_TYPES = ("new_song", "transfer_song", "new_album", "transfer_album")
_ENFORCED_PLANS = {Plan.SINGLE_SONG, Plan.FREE}


def load_subscription_strict(user_id: str) -> Optional[dict[str, Any]]:
    """Read the subscription row, RAISING on any error.

    ``billing.service.get_subscription`` deliberately swallows errors and returns
    None (right for display paths). Here that would be a hole: a Supabase blip would
    look like "no subscription" and let a Single Song user straight through the
    paywall. A genuinely missing row still returns None (treated as Free).
    """
    res = (
        get_service_client()
        .table("subscriptions")
        .select("*")
        .eq("user_id", user_id)
        .limit(1)
        .execute()
    )
    rows = res.data or []
    return rows[0] if rows else None


def releases_used_since(email: str, since: Optional[str]) -> int:
    """Count release submissions by ``email`` created at/after ``since``."""
    query = (
        get_service_client()
        .table("submissions")
        .select("id")
        .eq("user_email", (email or "").lower())
        .in_("submission_type", list(RELEASE_TYPES))
    )
    if since:
        query = query.gte("created_at", since)
    return len(query.execute().data or [])


def _governing_plan(row: Optional[dict[str, Any]]) -> Plan:
    """The plan whose release cap applies right now.

    A Single Song row stays Single Song after it is consumed (``status='expired'``),
    otherwise it would read as Free and get a fresh allowance. Every other lapsed
    row resolves to Free via ``effective_plan``; no row at all is Free.
    """
    if not row:
        return Plan.FREE
    if coerce_plan(row.get("plan")) is Plan.SINGLE_SONG:
        return Plan.SINGLE_SONG
    return effective_plan(row)


def quota_state(user_id: str, email: Optional[str], row: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Resolve ``{limited, max, used, remaining, locked}`` from an already-loaded row.

    ``limited`` is False for plans without an enforced cap. Performs no subscription
    read of its own; raises only if the submission count fails.
    """
    plan = _governing_plan(row)
    spec = get_spec(plan)
    if plan not in _ENFORCED_PLANS or spec.max_releases is None:
        return {"limited": False, "max": None, "used": 0, "remaining": None, "locked": False, "plan": plan.value}

    since = row.get("started_at") if (row and plan is Plan.SINGLE_SONG) else None
    used = releases_used_since(email or "", since)
    remaining = max(0, spec.max_releases - used)
    return {
        "limited": True,
        "max": spec.max_releases,
        "used": used,
        "remaining": remaining,
        "locked": remaining == 0,
        "plan": plan.value,
    }


def assert_release_quota(user: CurrentUser) -> None:
    """Raise 403 ``release_quota_exceeded`` when the user's plan is used up.

    Fails *closed* (503) if the subscription or the count cannot be read: this is
    the paywall, and a transient DB error must not become free unlimited releases.
    """
    try:
        row = load_subscription_strict(user.id)
        state = quota_state(user.id, user.email, row)
    except Exception as exc:
        _log.error("release quota check failed for %s: %s", user.id, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not verify your plan right now. Please try again.",
        ) from exc

    if state["locked"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error": "release_quota_exceeded",
                "plan": state["plan"],
                "max_releases": state["max"],
                "used": state["used"],
            },
        )
