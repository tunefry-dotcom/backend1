from __future__ import annotations

from datetime import datetime, timezone

from app.core.supabase_client import get_service_client
from app.modules.home.schemas import HomeContent

_TABLE = "home_content"
_ROW_ID = 1
# Added by migration 0021; dropped from a write if the columns do not exist yet.
_NEW_COLUMNS = {"hero_card", "site_numbers"}


def get_home_content() -> HomeContent:
    svc = get_service_client()
    try:
        resp = (
            svc.table(_TABLE)
            .select("*")
            .eq("id", _ROW_ID)
            .limit(1)
            .execute()
        )
        if resp.data:
            return HomeContent(**resp.data[0])
    except Exception as exc:
        # Table not yet created — return safe defaults rather than 500
        msg = str(exc)
        if (
            "PGRST205" in msg
            or "does not exist" in msg.lower()
            or "schema cache" in msg.lower()
        ):
            return HomeContent()
        raise
    return HomeContent()


def upsert_home_content(data: HomeContent) -> HomeContent:
    svc = get_service_client()
    payload = {
        "id": _ROW_ID,
        # thumbnail_url is a computed field — not a DB column
        **data.model_dump(exclude={"yt_testimonials": {"__all__": {"thumbnail_url"}}}),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        resp = svc.table(_TABLE).upsert(payload, on_conflict="id").execute()
    except Exception as exc:  # noqa: BLE001
        # Migration 0021 not run yet: save everything else, skip only the new columns.
        msg = str(exc).lower()
        if not ("pgrst204" in msg or ("column" in msg and ("does not exist" in msg or "could not find" in msg))):
            raise
        legacy = {k: v for k, v in payload.items() if k not in _NEW_COLUMNS}
        resp = svc.table(_TABLE).upsert(legacy, on_conflict="id").execute()
    if resp.data:
        return HomeContent(**resp.data[0])
    return data
