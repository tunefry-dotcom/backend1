"""Submission router — artists submit songs, albums, and support requests.

All endpoints require an authenticated session (httpOnly cookie or Bearer).
Form data is stored as JSONB.  File fields (cover_art, audio_file, audio_N)
are uploaded to R2 when configured; their R2 keys are stored instead of
the raw bytes.  Files are ignored gracefully if R2 is not configured.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import re
from typing import Annotated, Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.r2_client import (
    CONTENT_TYPE_BY_EXT,
    build_key,
    resolve_ext,
    upload_fileobj,
)
from app.core.supabase_client import get_service_client
from app.modules.auth.dependencies import CurrentUser, get_current_user
from app.modules.billing.plans import Plan
from app.modules.billing.service import effective_plan, get_subscription, mark_consumed
from app.modules.submissions.limits import assert_release_quota

_log = logging.getLogger(__name__)

router = APIRouter(prefix="/submissions", tags=["submissions"])


@router.get("/my")
async def my_submissions(
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    """Return the signed-in user's own submissions, newest first."""
    try:
        resp = (
            get_service_client()
            .table("submissions")
            .select("*")
            .eq("user_email", (current_user.email or "").lower())
            .order("created_at", desc=True)
            .execute()
        )
        return {"submissions": resp.data or []}
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Could not fetch submissions: {exc}",
        ) from exc


async def _parse_form(request: Request, user: Optional[CurrentUser] = None) -> dict:
    """Parse multipart/form-data into a plain dict, uploading files to R2.

    Two-pass approach:
      Pass 1 — collect all text fields and buffer UploadFile objects.
      Pass 2 — upload file fields to R2 with the now-known release name.

    File fields handled:
      cover_art     → validated (JPEG/PNG), uploaded, stored as cover_art_key
      audio_file    → validated (WAV/MP3/FLAC), uploaded, stored as audio_key
      audio_N       → album track N, uploaded, injected into songs[N-1].audio_key
      anything else → filename stored as {field}_name (e.g. evidence_name)

    Validation (``resolve_ext``) accepts a known extension, an alias of one
    (.jfif → .jpg …) or a known MIME type — the same rule as the frontend —
    and ALL files are validated before ANY is uploaded. Uploads stream from
    the spooled temp file (``upload_fileobj``) instead of loading into RAM.
    Every rejection is logged with user/file/type/size context.

    Falls back to filename-only storage when R2 is not configured.
    """
    form = await request.form()
    try:
        return await _process_form(form, user)
    finally:
        # Release the spooled temp files (large uploads live on disk) now,
        # instead of leaking them until garbage collection.
        await form.close()


async def _process_form(form, user: Optional[CurrentUser]) -> dict:
    data: dict = {}
    file_items: dict = {}  # field_key → UploadFile

    # ── Pass 1: text fields ────────────────────────────────────────────────
    for key, val in form.multi_items():
        if hasattr(val, "filename"):
            if val.filename:
                file_items[key] = val
        elif key not in data:
            data[key] = val

    # Decode JSON list fields
    for list_key in ("main_artists", "featured_artists", "songs"):
        if list_key in data and isinstance(data[list_key], str):
            try:
                data[list_key] = json.loads(data[list_key])
            except Exception:
                data[list_key] = []

    if not file_items:
        return data

    # ── Pass 2: file uploads ───────────────────────────────────────────────
    if not settings.r2_enabled or user is None:
        for key, uf in file_items.items():
            data[f"{key}_name"] = uf.filename
        return data

    artist_name = user.artist_name or (user.email or "unknown").split("@")[0]
    release_name = (data.get("song_title") or data.get("album_name") or "release").strip()
    # One id per submission: all of its files share a folder, but no other
    # submission (e.g. a resubmit of the same title) can collide with it.
    upload_id = uuid4().hex[:8]

    email = (user.email or "").lower()

    def _reject(field_key: str, uf, reason: str, detail: str) -> HTTPException:
        # Logged with full context so a "submission failed" report can be
        # answered from Render logs alone.
        _log.warning(
            "submission rejected user=%s field=%s file=%r type=%r size=%s reason=%s",
            email, field_key, uf.filename, uf.content_type, uf.size, reason,
        )
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)

    # Validate EVERY file before uploading ANY, so a bad track can't leave an
    # already-uploaded cover orphaned in R2.
    planned: list[tuple[str, object, str, int | None]] = []  # (field, file, ext, track)
    for field_key, uf in file_items.items():
        track_match = re.match(r"^audio_(\d+)$", field_key)
        if field_key == "cover_art":
            kind, label, track_num = "cover", "Cover art", None
        elif field_key == "audio_file" or track_match:
            track_num = int(track_match.group(1)) if track_match else None
            kind = "audio"
            label = f"Track {track_num} audio" if track_num else "Audio"
        else:
            # Unknown file field (e.g. evidence in claim-removal)
            data[f"{field_key}_name"] = uf.filename
            continue

        if not uf.size:
            raise _reject(field_key, uf, "empty", f"{label} file is empty. Please choose the file again.")
        ext = resolve_ext(uf.filename, uf.content_type, kind)
        if ext is None:
            allowed = "a JPEG or PNG image" if kind == "cover" else "a WAV, MP3, or FLAC file"
            raise _reject(
                field_key, uf, "type",
                f"{label} must be {allowed} (got '{uf.filename}').",
            )
        planned.append((field_key, uf, ext, track_num))

    for field_key, uf, ext, track_num in planned:
        file_type = "cover_art" if field_key == "cover_art" else "audio"
        r2_key = build_key(
            artist_name, release_name, file_type, ext,
            track_number=track_num, unique_id=upload_id,
        )
        ct = CONTENT_TYPE_BY_EXT.get(ext) or uf.content_type or "application/octet-stream"
        try:
            await run_in_threadpool(upload_fileobj, r2_key, uf.file, ct)
        except Exception as exc:
            _log.error(
                "R2 upload failed user=%s field=%s key=%s size=%s: %s",
                email, field_key, r2_key, uf.size, exc,
            )
            what = "Cover art" if field_key == "cover_art" else (
                f"Track {track_num}" if track_num else "Audio")
            raise HTTPException(502, f"{what} upload failed. Please try again.") from exc

        if field_key == "cover_art":
            data["cover_art_key"] = r2_key
        elif track_num is None:
            data["audio_key"] = r2_key
        else:
            songs = data.get("songs")
            if isinstance(songs, list) and 0 < track_num <= len(songs) and isinstance(songs[track_num - 1], dict):
                songs[track_num - 1]["audio_key"] = r2_key
            data[f"audio_{track_num}_key"] = r2_key

    return data


def _save(user: CurrentUser, submission_type: str, data: dict) -> None:
    try:
        get_service_client().table("submissions").insert(
            {
                "user_email": (user.email or "").lower(),
                "user_plan": user.plan.value,
                "submission_type": submission_type,
                "data": data,
            }
        ).execute()
    except Exception as exc:
        _log.error("submission insert failed (%s): %s", submission_type, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to save submission. Please try again.",
        ) from exc


async def _live_user(user: CurrentUser) -> CurrentUser:
    """The user as of NOW: tag the submission with the plan they have today.

    The JWT's plan can be up to an hour stale (e.g. right after a Single Song was
    used up), so read the live subscription. Falls back to the JWT plan if the row
    cannot be read, so a read error never blocks a submission.
    """
    row = await run_in_threadpool(get_subscription, user.id)
    if not row:
        return user
    return dataclasses.replace(user, plan=effective_plan(row))


async def _consume_if_single(user: CurrentUser) -> None:
    """A Single Song plan covers one release: once it is saved the plan ends and the
    user is on Free from then on (their next song is accepted as a Free-plan song).
    """
    row = await run_in_threadpool(get_subscription, user.id)
    if row and row.get("plan") == Plan.SINGLE_SONG.value:
        await run_in_threadpool(mark_consumed, user.id)


@router.post("/song", status_code=status.HTTP_201_CREATED)
async def submit_song(
    request: Request,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    # Before the body is parsed, so a refused release uploads nothing.
    await run_in_threadpool(assert_release_quota, current_user)
    data = await _parse_form(request, user=current_user)
    sub_type = data.pop("submission_type", "new_song")
    if sub_type not in ("new_song", "transfer_song"):
        sub_type = "new_song"
    _save(await _live_user(current_user), sub_type, data)
    await _consume_if_single(current_user)
    return {"ok": True}


@router.post("/album", status_code=status.HTTP_201_CREATED)
async def submit_album(
    request: Request,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    # Before the body is parsed, so a refused release uploads nothing.
    await run_in_threadpool(assert_release_quota, current_user)
    data = await _parse_form(request, user=current_user)
    sub_type = data.pop("submission_type", "new_album")
    if sub_type not in ("new_album", "transfer_album"):
        sub_type = "new_album"
    _save(await _live_user(current_user), sub_type, data)
    await _consume_if_single(current_user)
    return {"ok": True}


@router.post("/profile-mismatch", status_code=status.HTTP_201_CREATED)
async def submit_profile_mismatch(
    request: Request,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    data = await _parse_form(request, user=current_user)
    _save(current_user, "profile_mismatch", data)
    return {"ok": True}


@router.post("/claim-removal", status_code=status.HTTP_201_CREATED)
async def submit_claim_removal(
    request: Request,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    data = await _parse_form(request, user=current_user)
    _save(current_user, "claim_removal", data)
    return {"ok": True}


@router.post("/insta-link", status_code=status.HTTP_201_CREATED)
async def submit_insta_link(
    request: Request,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    data = await _parse_form(request, user=current_user)
    _save(current_user, "insta_link", data)
    return {"ok": True}
