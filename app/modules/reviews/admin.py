"""Admin endpoints for artist reviews (Secret Panel → Master Home).

Mounted at /admin/reviews; every route requires the X-Admin-Secret header.
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from starlette.concurrency import run_in_threadpool

from app.core import spotify
from app.core.config import settings
from app.core.r2_client import delete_keys, upload_bytes, upload_fileobj
from app.modules.admin.router import _require_admin
from app.modules.reviews import service as svc
from app.modules.reviews.schemas import (
    AdminReviewCreate,
    AdminReviewOut,
    AdminReviewUpdate,
    ReorderRequest,
    SpotifyLookupRequest,
    SpotifyLookupResponse,
)

_log = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/reviews", tags=["admin-reviews"], dependencies=[Depends(_require_admin)])


def _expect(kind: str) -> str:
    return "track" if kind == "showcase" else "artist"


async def _lookup(url: str, kind: str) -> spotify.SpotifyMeta:
    try:
        return await spotify.fetch_meta(url, expect=_expect(kind))
    except spotify.SpotifyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def _store_image(image_url: str, key: str) -> Optional[str]:
    """Copy a Spotify image into R2 under an SEO file name. Falls back to the
    Spotify CDN URL itself if the copy fails (card still renders)."""
    if not image_url:
        return None
    if not settings.r2_enabled:
        return image_url
    try:
        data, ctype = await spotify.download_image(image_url)
        await run_in_threadpool(upload_bytes, key, data, ctype)
        return key
    except Exception as exc:  # noqa: BLE001 — degrade to the remote URL, never block the save
        _log.warning("review image copy failed key=%s err=%s", key, exc)
        return image_url


def _not_found(exc: Exception) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Review not found.")


@router.post("/spotify-lookup", response_model=SpotifyLookupResponse)
async def spotify_lookup(body: SpotifyLookupRequest) -> SpotifyLookupResponse:
    meta = await _lookup(body.url, body.kind)
    return SpotifyLookupResponse(
        kind=meta.kind, url=meta.url, name=meta.name,
        artist_name=meta.artist_name, image_url=meta.image_url,
    )


@router.get("", response_model=list[AdminReviewOut])
async def list_reviews() -> list[AdminReviewOut]:
    try:
        return [svc.to_admin(r) for r in svc.list_all()]
    except Exception as exc:
        msg = str(exc)
        if "PGRST205" in msg or "does not exist" in msg.lower() or "schema cache" in msg.lower():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="artist_reviews table missing — run supabase/migrations/0017_artist_reviews.sql.",
            ) from exc
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Could not load reviews: {exc}") from exc


@router.post("", response_model=AdminReviewOut, status_code=status.HTTP_201_CREATED)
async def create_review(body: AdminReviewCreate) -> AdminReviewOut:
    meta = await _lookup(body.spotify_url, body.kind)
    artist_name = (body.artist_name or meta.artist_name or "").strip()
    track_name = meta.name if body.kind == "showcase" else ""
    slug = svc.unique_slug(svc.slug_base(artist_name, track_name), svc.existing_slugs())

    row: dict = {
        "kind": body.kind,
        "slug": slug,
        "is_published": False,
        "sort_order": svc.next_sort_order(body.kind),
        "artist_name": artist_name,
        "genre": body.genre.strip(),
        "city": body.city.strip(),
        "role": body.role.strip(),
        "review_text": body.review_text.strip(),
        "rating": body.rating,
        "created_at": svc.now_iso(),
        "updated_at": svc.now_iso(),
    }
    if body.kind == "showcase":
        row["track_spotify_url"] = meta.url
        row["track_name"] = track_name
        row["artist_spotify_url"] = body.artist_spotify_url.strip()
        row["cover_image_key"] = await _store_image(meta.image_url, svc.cover_key(slug))
    else:
        row["artist_spotify_url"] = meta.url
        row["artist_image_key"] = await _store_image(meta.image_url, svc.profile_key(slug))
    try:
        saved = svc.insert_row(row)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Could not save review: {exc}") from exc
    return svc.to_admin(saved)


@router.patch("/{review_id}", response_model=AdminReviewOut)
async def update_review(review_id: str, body: AdminReviewUpdate) -> AdminReviewOut:
    try:
        row = svc.get_row(review_id)
    except svc.ReviewNotFound as exc:
        raise _not_found(exc) from exc

    fields: dict = {}
    for name in ("artist_name", "artist_spotify_url", "genre", "city", "role", "review_text"):
        val = getattr(body, name)
        if val is not None:
            fields[name] = val.strip()
    if body.rating is not None:
        fields["rating"] = body.rating
    elif body.clear_rating:
        fields["rating"] = None

    if body.spotify_url:
        meta = await _lookup(body.spotify_url, row["kind"])
        if row["kind"] == "showcase":
            fields["track_spotify_url"] = meta.url
            fields["track_name"] = meta.name
            fields["cover_image_key"] = await _store_image(meta.image_url, svc.cover_key(row["slug"]))
        else:
            fields["artist_spotify_url"] = meta.url
            fields["artist_image_key"] = await _store_image(meta.image_url, svc.profile_key(row["slug"]))
        if not (fields.get("artist_name") or row.get("artist_name")) and meta.artist_name:
            fields["artist_name"] = meta.artist_name

    if body.is_published is not None:
        if body.is_published:
            problem = svc.publish_problem({**row, **fields})
            if problem:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=problem)
            if not row.get("published_at"):
                fields["published_at"] = svc.now_iso()
        fields["is_published"] = body.is_published
    elif row.get("is_published"):
        # Editing a live review must not leave it in an unpublishable state.
        problem = svc.publish_problem({**row, **fields})
        if problem:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=problem)

    if not fields:
        return svc.to_admin(row)
    try:
        return svc.to_admin(svc.update_row(review_id, fields))
    except svc.ReviewNotFound as exc:
        raise _not_found(exc) from exc


@router.post("/{review_id}/video", response_model=AdminReviewOut)
async def upload_video(
    review_id: str,
    file: UploadFile = File(...),
    duration_s: Optional[float] = Form(default=None),
) -> AdminReviewOut:
    if not settings.r2_enabled:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="R2 storage is not configured.")
    try:
        row = svc.get_row(review_id)
    except svc.ReviewNotFound as exc:
        raise _not_found(exc) from exc
    if row.get("kind") != "showcase":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only showcase cards take a video.")

    ext = svc.resolve_video_ext(file.filename, file.content_type)
    if not ext:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Video must be MP4, WebM or MOV.")
    size = file.size
    if size is None:
        file.file.seek(0, 2)
        size = file.file.tell()
        file.file.seek(0)
    if not size:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="The video file is empty.")
    if size > svc.MAX_VIDEO_BYTES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Video must be 200 MB or smaller.")

    key = svc.video_key(row["slug"], ext)
    content_type = svc.VIDEO_TYPES[ext]
    try:
        await run_in_threadpool(upload_fileobj, key, file.file, content_type)
    except Exception as exc:
        _log.warning("review video upload failed id=%s key=%s err=%s", review_id, key, exc)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Video upload to R2 failed: {exc}") from exc
    finally:
        await file.close()

    old = row.get("video_key")
    if old and old != key and svc.is_storage_key(old):
        try:
            await run_in_threadpool(delete_keys, [old])
        except Exception as exc:  # noqa: BLE001 — orphan is harmless, log only
            _log.warning("old review video delete failed key=%s err=%s", old, exc)

    fields = {
        "video_key": key,
        "video_content_type": content_type,
        "video_duration_s": int(round(duration_s)) if duration_s and duration_s > 0 else None,
    }
    return svc.to_admin(svc.update_row(review_id, fields))


@router.put("/order")
async def reorder_reviews(body: ReorderRequest) -> dict:
    svc.reorder(body.ids)
    return {"ok": True}


@router.delete("/{review_id}")
async def delete_review(review_id: str) -> dict:
    try:
        row = svc.get_row(review_id)
    except svc.ReviewNotFound as exc:
        raise _not_found(exc) from exc
    svc.delete_row(review_id)
    keys = [k for k in (row.get("video_key"), row.get("cover_image_key"), row.get("artist_image_key")) if svc.is_storage_key(k)]
    if keys and settings.r2_enabled:
        try:
            await run_in_threadpool(delete_keys, keys)
        except Exception as exc:  # noqa: BLE001 — row is gone; orphaned objects are harmless
            _log.warning("review media delete failed id=%s keys=%s err=%s", review_id, keys, exc)
    return {"deleted": 1}
