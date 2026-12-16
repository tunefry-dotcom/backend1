"""Artist reviews of Tunefry (home flip cards + quote cards + /reviews pages)."""

from __future__ import annotations

import logging
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import quote
from uuid import uuid4

from app.core.config import settings
from app.core.supabase_client import get_service_client
from app.modules.reviews.schemas import AdminReviewOut, ReviewOut

_log = logging.getLogger(__name__)

TABLE = "artist_reviews"
KEY_PREFIX = "reviews/"
SLUG_SUFFIX = "-tunefry-review"

# Publishing rules — every review becomes its own indexable page, so it needs
# real text (a video alone is a thin page).
MIN_SHOWCASE_TEXT = 40
MIN_QUOTE_TEXT = 20

VIDEO_TYPES: dict[str, str] = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
}
VIDEO_EXT_BY_MIME: dict[str, str] = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
}
MAX_VIDEO_BYTES = 200 * 1024 * 1024


class ReviewNotFound(Exception):
    pass


def _ascii_slug(text: str, max_len: int = 50) -> str:
    norm = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-z0-9]+", "-", norm.lower()).strip("-")
    return s[:max_len].strip("-")


def slug_base(artist_name: str, fallback: str = "") -> str:
    """'Gold Doz' → 'gold-doz-tunefry-review'. Non-Latin names (no ASCII left
    after transliteration) fall back to the track name, then a random id."""
    stem = _ascii_slug(artist_name) or _ascii_slug(fallback) or f"artist-{uuid4().hex[:8]}"
    return f"{stem}{SLUG_SUFFIX}"


def unique_slug(base: str, existing: set[str]) -> str:
    if base not in existing:
        return base
    stem = base[: -len(SLUG_SUFFIX)] if base.endswith(SLUG_SUFFIX) else base
    n = 2
    while f"{stem}-{n}{SLUG_SUFFIX}" in existing:
        n += 1
    return f"{stem}-{n}{SLUG_SUFFIX}"


def cover_key(slug: str) -> str:
    return f"{KEY_PREFIX}{slug}.jpg"


def profile_key(slug: str) -> str:
    return f"{KEY_PREFIX}{slug}-spotify-profile.jpg"


def video_key(slug: str, ext: str) -> str:
    return f"{KEY_PREFIX}{slug}{ext}"


def resolve_video_ext(filename: str | None, content_type: str | None) -> Optional[str]:
    name = (filename or "").lower().strip()
    ext = name[name.rfind("."):] if "." in name else ""
    if ext in VIDEO_TYPES:
        return ".mp4" if ext == ".m4v" else ext
    return VIDEO_EXT_BY_MIME.get((content_type or "").split(";")[0].strip().lower())


def media_url(key: Optional[str]) -> str:
    """Public URL for a stored key. A full https URL (image-copy fallback when
    R2 was unavailable) is returned as-is."""
    if not key:
        return ""
    if key.startswith("http://") or key.startswith("https://"):
        return key
    base = settings.r2_public_base_url.rstrip("/")
    if base:
        return f"{base}/{quote(key)}"
    return f"{settings.oauth_callback_base_url.rstrip('/')}/reviews/media/{quote(key)}"


def is_storage_key(key: Optional[str]) -> bool:
    return bool(key) and key.startswith(KEY_PREFIX)


def _public_fields(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "slug": row.get("slug") or "",
        "kind": row.get("kind") or "quote",
        "artist_name": row.get("artist_name") or "",
        "artist_spotify_url": row.get("artist_spotify_url") or "",
        "artist_image_url": media_url(row.get("artist_image_key")),
        "track_spotify_url": row.get("track_spotify_url") or "",
        "track_name": row.get("track_name") or "",
        "cover_image_url": media_url(row.get("cover_image_key")),
        "genre": row.get("genre") or "",
        "city": row.get("city") or "",
        "role": row.get("role") or "",
        "review_text": row.get("review_text") or "",
        "rating": row.get("rating"),
        "video_url": media_url(row.get("video_key")),
        "video_content_type": row.get("video_content_type") or "",
        "video_duration_s": row.get("video_duration_s"),
        "published_at": row.get("published_at"),
        "updated_at": row.get("updated_at"),
    }


def to_public(row: dict[str, Any]) -> ReviewOut:
    return ReviewOut(**_public_fields(row))


def to_admin(row: dict[str, Any]) -> AdminReviewOut:
    return AdminReviewOut(
        **_public_fields(row),
        id=str(row.get("id")),
        is_published=bool(row.get("is_published")),
        sort_order=int(row.get("sort_order") or 0),
        video_key=row.get("video_key"),
        cover_image_key=row.get("cover_image_key"),
        artist_image_key=row.get("artist_image_key"),
        created_at=row.get("created_at"),
    )


def publish_problem(row: dict[str, Any]) -> Optional[str]:
    """Why this row can't be published yet, or None if it can."""
    text = (row.get("review_text") or "").strip()
    if not (row.get("artist_name") or "").strip():
        return "Add the artist name before publishing."
    if row.get("kind") == "showcase":
        if not row.get("cover_image_key"):
            return "Fetch the Spotify song first so the card has cover art."
        if not row.get("video_key"):
            return "Upload the testimonial video before publishing."
        if len(text) < MIN_SHOWCASE_TEXT:
            return (
                f"Add a short quote or the video transcript (at least {MIN_SHOWCASE_TEXT} "
                "characters). Google needs text on the review page."
            )
    elif len(text) < MIN_QUOTE_TEXT:
        return f"Write the review (at least {MIN_QUOTE_TEXT} characters) before publishing."
    return None


def _is_missing_table(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "pgrst205" in msg or "does not exist" in msg or "schema cache" in msg


def _sorted(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda r: (int(r.get("sort_order") or 0), str(r.get("created_at") or "")))


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Queries ────────────────────────────────────────────────────────────────

def list_published(kind: Optional[str] = None) -> list[ReviewOut]:
    svc = get_service_client()
    try:
        q = svc.table(TABLE).select("*").eq("is_published", True)
        if kind:
            q = q.eq("kind", kind)
        rows = q.order("sort_order").execute().data or []
    except Exception as exc:
        if _is_missing_table(exc):  # migration 0017 not run yet → empty, not 500
            return []
        raise
    rows = [r for r in rows if r.get("is_published") and (not kind or r.get("kind") == kind)]
    return [to_public(r) for r in _sorted(rows)]


def get_published(slug: str) -> ReviewOut:
    svc = get_service_client()
    try:
        rows = svc.table(TABLE).select("*").eq("slug", slug).limit(1).execute().data or []
    except Exception as exc:
        if _is_missing_table(exc):
            raise ReviewNotFound(slug) from exc
        raise
    row = next((r for r in rows if r.get("slug") == slug), None)
    if not row or not row.get("is_published"):
        raise ReviewNotFound(slug)
    return to_public(row)


def list_all() -> list[dict[str, Any]]:
    svc = get_service_client()
    rows = svc.table(TABLE).select("*").order("sort_order").execute().data or []
    return _sorted(rows)


def get_row(review_id: str) -> dict[str, Any]:
    svc = get_service_client()
    rows = svc.table(TABLE).select("*").eq("id", review_id).limit(1).execute().data or []
    row = next((r for r in rows if str(r.get("id")) == review_id), None)
    if not row:
        raise ReviewNotFound(review_id)
    return row


def existing_slugs() -> set[str]:
    svc = get_service_client()
    rows = svc.table(TABLE).select("slug").execute().data or []
    return {r.get("slug") for r in rows if r.get("slug")}


def next_sort_order(kind: str) -> int:
    svc = get_service_client()
    rows = svc.table(TABLE).select("sort_order,kind").eq("kind", kind).execute().data or []
    orders = [int(r.get("sort_order") or 0) for r in rows if r.get("kind") == kind]
    return (max(orders) + 1) if orders else 0


def insert_row(row: dict[str, Any]) -> dict[str, Any]:
    svc = get_service_client()
    res = svc.table(TABLE).insert(row).execute()
    data = res.data or []
    return data[0] if isinstance(data, list) and data else row


def update_row(review_id: str, fields: dict[str, Any]) -> dict[str, Any]:
    svc = get_service_client()
    fields = {**fields, "updated_at": now_iso()}
    res = svc.table(TABLE).update(fields).eq("id", review_id).execute()
    data = res.data or []
    if isinstance(data, list) and data:
        return data[0]
    raise ReviewNotFound(review_id)


def delete_row(review_id: str) -> None:
    svc = get_service_client()
    svc.table(TABLE).delete().eq("id", review_id).execute()


def reorder(ids: list[str]) -> None:
    svc = get_service_client()
    for i, rid in enumerate(ids):
        svc.table(TABLE).update({"sort_order": i}).eq("id", rid).execute()
