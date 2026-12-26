"""Release cap for the Free plan (owner's decision, 2026-12-27).

Free accounts get ``PLAN_SPECS[Plan.FREE].max_releases`` releases in total, after
which only a paid plan allows more. Paid plans are never checked here.

- Counted, not stored: every release submission the account has ever made,
  including ones migrated from the old site. Declined releases don't count, so a
  rejected song frees its slot.
- "Free" means the *effective* plan, so a lapsed paid plan or a used-up Single
  Song is held to the same cap.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from fastapi import HTTPException, status

from app.core.supabase_client import get_service_client
from app.modules.auth.dependencies import CurrentUser
from app.modules.billing.plans import Plan, get_spec
from app.modules.billing.service import effective_plan

_log = logging.getLogger(__name__)

RELEASE_TYPES = ("new_song", "transfer_song", "new_album", "transfer_album")


def load_subscription_strict(user_id: str) -> Optional[dict[str, Any]]:
    """Read the subscription row, RAISING on any error.

    ``billing.service.get_subscription`` swallows errors and returns None, which
    here would read as "Free" and could wrongly block a paying user.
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


def free_releases_used(email: str) -> int:
    """Count the account's releases that hold a slot (everything but declined)."""
    res = (
        get_service_client()
        .table("submissions")
        .select("id")
        .eq("user_email", (email or "").lower())
        .in_("submission_type", list(RELEASE_TYPES))
        .neq("status", "declined")
        .execute()
    )
    return len(res.data or [])


def quota_state(email: Optional[str], row: Optional[dict[str, Any]]) -> dict[str, Any]:
    """``{limited, max, used, remaining, locked}`` for an already-loaded row.

    No row means Free. Paid plans are ``limited: False`` and cost no query.
    """
    plan = effective_plan(row) if row else Plan.FREE
    cap = get_spec(Plan.FREE).max_releases
    if plan is not Plan.FREE or cap is None:
        return {"limited": False, "max": None, "used": 0, "remaining": None, "locked": False}

    used = free_releases_used(email or "")
    remaining = max(0, cap - used)
    return {"limited": True, "max": cap, "used": used, "remaining": remaining, "locked": remaining == 0}


def assert_release_quota(user: CurrentUser) -> None:
    """Raise 403 ``release_quota_exceeded`` when a Free account is out of releases.

    Fails closed (503) if the plan or count can't be read: it runs before any
    file is uploaded, so the artist just retries.
    """
    try:
        state = quota_state(user.email, load_subscription_strict(user.id))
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
                "plan": Plan.FREE.value,
                "max_releases": state["max"],
                "used": state["used"],
            },
        )
