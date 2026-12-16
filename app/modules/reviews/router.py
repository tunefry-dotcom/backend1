"""Public artist-review endpoints: list, detail, and the media streaming proxy."""

from __future__ import annotations

import logging
from typing import Iterator, Optional

from botocore.exceptions import ClientError
from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.r2_client import get_object, head_object
from app.modules.reviews import service as review_service
from app.modules.reviews.schemas import ReviewKind, ReviewOut

_log = logging.getLogger(__name__)

router = APIRouter(prefix="/reviews", tags=["reviews"])

_CHUNK = 256 * 1024
_MEDIA_CACHE = "public, max-age=86400"


@router.get("", response_model=list[ReviewOut])
async def list_reviews(response: Response, kind: Optional[ReviewKind] = Query(default=None)) -> list[ReviewOut]:
    response.headers["Cache-Control"] = "public, max-age=60"
    return review_service.list_published(kind)


def _iter_body(body) -> Iterator[bytes]:
    try:
        for chunk in body.iter_chunks(_CHUNK):
            yield chunk
    finally:
        body.close()


def _client_error_code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


@router.api_route("/media/{key:path}", methods=["GET", "HEAD"], include_in_schema=False)
async def stream_media(key: str, request: Request) -> Response:
    """Stream a review video/image from R2 at a stable URL (Range-aware, so
    <video> seeking and Google's video fetcher work). Only reviews/* keys."""
    if not key.startswith(review_service.KEY_PREFIX) or ".." in key:
        raise HTTPException(status_code=404, detail="Not found.")
    if not settings.r2_enabled:
        raise HTTPException(status_code=404, detail="Storage not configured.")

    if request.method == "HEAD":
        try:
            meta = await run_in_threadpool(head_object, key)
        except ClientError as exc:
            if _client_error_code(exc) in ("404", "NoSuchKey", "NotFound"):
                raise HTTPException(status_code=404, detail="Not found.") from exc
            raise
        return Response(
            status_code=200,
            headers={
                "Content-Length": str(meta.get("ContentLength", 0)),
                "Content-Type": meta.get("ContentType") or "application/octet-stream",
                "Accept-Ranges": "bytes",
                "Cache-Control": _MEDIA_CACHE,
            },
        )

    range_header = request.headers.get("range")
    if range_header and not range_header.strip().lower().startswith("bytes="):
        range_header = None
    try:
        obj = await run_in_threadpool(get_object, key, range_header)
    except ClientError as exc:
        code = _client_error_code(exc)
        if code in ("404", "NoSuchKey", "NotFound"):
            raise HTTPException(status_code=404, detail="Not found.") from exc
        if code in ("InvalidRange", "416"):
            return Response(status_code=416, headers={"Accept-Ranges": "bytes"})
        _log.warning("review media fetch failed key=%s code=%s", key, code)
        raise HTTPException(status_code=502, detail="Media temporarily unavailable.") from exc

    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": _MEDIA_CACHE,
        "Content-Length": str(obj.get("ContentLength", 0)),
    }
    if obj.get("ETag"):
        headers["ETag"] = obj["ETag"]
    status_code = 200
    if obj.get("ContentRange"):
        headers["Content-Range"] = obj["ContentRange"]
        status_code = 206
    return StreamingResponse(
        _iter_body(obj["Body"]),
        status_code=status_code,
        media_type=obj.get("ContentType") or "application/octet-stream",
        headers=headers,
    )


@router.get("/{slug}", response_model=ReviewOut)
async def get_review(slug: str, response: Response) -> ReviewOut:
    try:
        review = review_service.get_published(slug)
    except review_service.ReviewNotFound as exc:
        raise HTTPException(status_code=404, detail="Review not found.") from exc
    response.headers["Cache-Control"] = "public, max-age=60"
    return review
