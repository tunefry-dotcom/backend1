"""Referrals router — the artist-facing Refer & Earn dashboard endpoint."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from app.modules.auth.dependencies import CurrentUser, get_current_user
from app.modules.referrals import service
from app.modules.referrals import settings as referral_settings

router = APIRouter(prefix="/referrals", tags=["referrals"])


@router.get("/me")
async def my_referrals(current_user: Annotated[CurrentUser, Depends(get_current_user)]) -> dict:
    """Own referral code, referred users, and total referral commission earned."""
    return service.list_my_referrals(current_user.id)


@router.get("/settings")
async def referral_settings_public() -> dict:
    """Public (no auth): the live commission %, for the marketing page and SEO tags."""
    return {"commission_pct": float(referral_settings.commission_pct())}
