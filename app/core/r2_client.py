"""Cloudflare R2 client — S3-compatible file storage via boto3."""

from __future__ import annotations

import os
import re
from functools import lru_cache

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from app.core.config import settings

# Allowed MIME types and extensions (server-side guard; client validates too)
ALLOWED_AUDIO_TYPES: frozenset[str] = frozenset({
    "audio/wav", "audio/x-wav", "audio/wave",
    "audio/mpeg",         # MP3
    "audio/flac", "audio/x-flac",
    "audio/octet-stream", # some browsers report this for wav/flac
})
ALLOWED_AUDIO_EXTENSIONS: frozenset[str] = frozenset({".wav", ".mp3", ".flac"})

ALLOWED_COVER_TYPES: frozenset[str] = frozenset({"image/jpeg", "image/png", "image/jpg"})
ALLOWED_COVER_EXTENSIONS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png"})

# Extensions that are the same format under another name. Windows/Chrome save
# JPEGs as .jfif by default — the frontend accepted those (MIME image/jpeg)
# while the backend rejected them on extension, so artists hit a 400 on every
# retry. Keep in sync with EXT_ALIASES in the frontend's src/lib/r2upload.js.
_EXT_ALIASES: dict[str, str] = {
    ".jfif": ".jpg", ".jpe": ".jpg", ".pjpeg": ".jpg", ".pjp": ".jpg",
    ".wave": ".wav",
    ".mpga": ".mp3", ".mp2a": ".mp3",
}
_MIME_TO_EXT: dict[str, str] = {
    "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/pjpeg": ".jpg", "image/png": ".png",
    "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/wave": ".wav", "audio/vnd.wave": ".wav",
    "audio/mpeg": ".mp3", "audio/mp3": ".mp3",
    "audio/flac": ".flac", "audio/x-flac": ".flac",
}
CONTENT_TYPE_BY_EXT: dict[str, str] = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".wav": "audio/wav", ".mp3": "audio/mpeg", ".flac": "audio/flac",
}


def resolve_ext(filename: str | None, content_type: str | None, kind: str) -> str | None:
    """Canonical extension for an uploaded file, or None if it isn't allowed.

    ``kind`` is "cover" or "audio". Accepts what the frontend accepts: a known
    extension (or an alias of one), else a known MIME type — so a valid file
    is never rejected just because of its name.
    """
    allowed = ALLOWED_COVER_EXTENSIONS if kind == "cover" else ALLOWED_AUDIO_EXTENSIONS
    ext = os.path.splitext((filename or "").strip().lower())[1]
    ext = _EXT_ALIASES.get(ext, ext)
    if ext in allowed:
        return ext
    by_mime = _MIME_TO_EXT.get((content_type or "").split(";")[0].strip().lower())
    return by_mime if by_mime in allowed else None


@lru_cache(maxsize=1)
def _get_r2() -> "boto3.client":
    return boto3.client(
        "s3",
        endpoint_url=settings.r2_endpoint_url,
        aws_access_key_id=settings.r2_access_key_id,
        aws_secret_access_key=settings.r2_secret_access_key,
        config=Config(signature_version="s3v4"),
        region_name="auto",
    )


def get_r2_client() -> "boto3.client":
    return _get_r2()


def sanitize_key_part(name: str) -> str:
    """Lowercase, strip special chars, collapse whitespace/underscores → safe path segment."""
    name = name.lower().strip()
    name = re.sub(r"[^\w\s-]", "", name)
    name = re.sub(r"[\s_-]+", "_", name)
    name = name.strip("_")
    return (name or "unknown")[:80]


def build_key(
    artist_name: str,
    release_name: str,
    file_type: str,
    ext: str,
    track_number: int | None = None,
    unique_id: str | None = None,
) -> str:
    """Build the R2 object key.

    Structure:
      {artist}/{release}[_{unique_id}]/cover_art.{ext}
      {artist}/{release}[_{unique_id}]/audio.{ext}       ← single song
      {artist}/{release}[_{unique_id}]/track_NN.{ext}    ← album track

    ``unique_id`` makes the folder unique per submission, so a resubmit of the
    same title never shares (or overwrites) an earlier submission's objects.
    Keys created before it was introduced have no suffix and stay valid.
    """
    artist = sanitize_key_part(artist_name)
    release = sanitize_key_part(release_name)
    if unique_id:
        release = f"{release}_{sanitize_key_part(unique_id)}"
    if file_type == "cover_art":
        filename = f"cover_art{ext}"
    elif file_type == "audio" and track_number is not None:
        filename = f"track_{track_number:02d}{ext}"
    else:
        filename = f"audio{ext}"
    return f"{artist}/{release}/{filename}"


def presign_put(key: str, content_type: str, expires_in: int = 3600) -> str:
    """Return a presigned PUT URL valid for `expires_in` seconds."""
    return _get_r2().generate_presigned_url(
        "put_object",
        Params={
            "Bucket": settings.r2_bucket_name,
            "Key": key,
            "ContentType": content_type,
        },
        ExpiresIn=expires_in,
        HttpMethod="PUT",
    )


def presign_get(key: str, expires_in: int = 900) -> str:
    """Return a presigned GET URL valid for `expires_in` seconds (default 15 min)."""
    return _get_r2().generate_presigned_url(
        "get_object",
        Params={"Bucket": settings.r2_bucket_name, "Key": key},
        ExpiresIn=expires_in,
    )


def object_exists(key: str) -> bool:
    """True if ``key`` exists in the bucket; False on a 404. Other errors raise."""
    try:
        _get_r2().head_object(Bucket=settings.r2_bucket_name, Key=key)
        return True
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code in ("404", "NoSuchKey", "NotFound"):
            return False
        raise


def upload_bytes(key: str, content: bytes, content_type: str) -> None:
    """Upload raw bytes directly to R2 (used by the backend submissions handler)."""
    _get_r2().put_object(
        Bucket=settings.r2_bucket_name,
        Key=key,
        Body=content,
        ContentType=content_type,
    )


def upload_fileobj(key: str, fileobj, content_type: str) -> None:
    """Stream a file-like object to R2 (managed multipart for large files).

    Unlike ``upload_bytes`` the file is never fully loaded into memory —
    important for 100MB+ WAV masters on a small instance. Blocking: call it
    via ``run_in_threadpool`` from async code.
    """
    fileobj.seek(0)
    _get_r2().upload_fileobj(
        fileobj,
        settings.r2_bucket_name,
        key,
        ExtraArgs={"ContentType": content_type},
    )


def delete_keys(keys: list[str]) -> None:
    """Best-effort batch delete of R2 objects. Ignores empty keys and no-ops."""
    objs = [{"Key": k} for k in keys if k]
    if not objs:
        return
    _get_r2().delete_objects(
        Bucket=settings.r2_bucket_name,
        Delete={"Objects": objs, "Quiet": True},
    )


def get_object(key: str, range_header: str | None = None) -> dict:
    """GET an object (optionally a byte range, e.g. "bytes=0-1023").

    Returns boto3's response dict: ``Body`` (StreamingBody), ``ContentLength``,
    ``ContentType``, ``ContentRange`` (only for ranged reads), ``ETag``.
    Raises botocore ``ClientError`` (NoSuchKey / InvalidRange …). Blocking.
    """
    params: dict = {"Bucket": settings.r2_bucket_name, "Key": key}
    if range_header:
        params["Range"] = range_header
    return _get_r2().get_object(**params)


def head_object(key: str) -> dict:
    """HEAD an object → boto3 response (ContentLength, ContentType, ETag). Blocking."""
    return _get_r2().head_object(Bucket=settings.r2_bucket_name, Key=key)
