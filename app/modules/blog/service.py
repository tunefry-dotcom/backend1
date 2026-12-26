from __future__ import annotations

import logging
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import uuid4

from fastapi import HTTPException, UploadFile, status
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.r2_client import delete_keys, upload_bytes
from app.core.supabase_client import get_service_client

_log = logging.getLogger(__name__)

_TABLE = "blog_posts"

# WebP only: smaller files load faster (LCP) and Google indexes WebP natively.
WEBP_CONTENT_TYPE = "image/webp"
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB
WEBP_ONLY_MESSAGE = "Only WebP images are allowed (they load faster and rank better). Convert JPG/PNG at squoosh.app."

# SEO columns added by migration 0018. Writes degrade without them.
SEO_FIELDS = ("focus_keyword", "meta_description", "image_alt", "previous_slugs")

SLUG_SUFFIX = "-blog"
SLUG_MAX_LEN = 90
_SLUG_BASE_MAX = 75
_VALID_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_STOP_WORDS = frozenset(
    "a an the of and or for to in on at by with from is are was be as into its it this that".split()
)


def ascii_slug(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", norm.lower()).strip("-")


def _trim_words(slug: str, max_len: int) -> str:
    if len(slug) <= max_len:
        return slug
    cut = slug[:max_len]
    return (cut.rsplit("-", 1)[0] if "-" in cut else cut).strip("-")


def slug_stem(author_name: str, title: str) -> str:
    """'akashworldwide' + 'The Creative Journey of an Indian Producer' →
    'akashworldwide-creative-journey-indian-producer' (stop-words dropped from
    the title, author words not repeated when the title already starts with them)."""
    author = ascii_slug(author_name)
    words = [w for w in ascii_slug(title).split("-") if w and w not in _STOP_WORDS]
    author_words = author.split("-") if author else []
    if author_words and words[: len(author_words)] == author_words:
        words = words[len(author_words):]
    stem = "-".join([*author_words, *words]) or "tunefry-daily"
    return _trim_words(stem, _SLUG_BASE_MAX)


def build_slug(author_name: str, title: str) -> str:
    return f"{slug_stem(author_name, title)}{SLUG_SUFFIX}"


def normalize_slug(raw: str) -> str:
    """Admin- or AI-supplied slug → a valid one ending in '-blog'."""
    slug = _trim_words(ascii_slug(raw), SLUG_MAX_LEN - len(SLUG_SUFFIX))
    if not slug:
        return ""
    if not slug.endswith(SLUG_SUFFIX) and slug != SLUG_SUFFIX.strip("-"):
        slug = f"{slug}{SLUG_SUFFIX}"
    return slug


def is_valid_slug(slug: str) -> bool:
    return bool(slug) and len(slug) <= SLUG_MAX_LEN and bool(_VALID_SLUG_RE.match(slug))


def slugify(title: str) -> str:
    """Legacy helper kept for callers outside the blog flow."""
    return build_slug("", title)


class SlugTaken(ValueError):
    def __init__(self, suggestion: str) -> None:
        super().__init__("slug_taken")
        self.suggestion = suggestion


def _is_unique_violation(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "duplicate key" in msg or "unique" in msg or "23505" in msg


def _is_missing_column(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "pgrst204" in msg or ("column" in msg and ("does not exist" in msg or "could not find" in msg))


def _without_seo(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k not in SEO_FIELDS}


def slug_taken(slug: str, *, exclude_id: Optional[str] = None) -> bool:
    """True if a post uses `slug` now, or used it before (old URLs redirect)."""
    svc = get_service_client()
    res = svc.table(_TABLE).select("id,slug").eq("slug", slug).limit(5).execute()
    if any(r.get("slug") == slug and r.get("id") != exclude_id for r in (res.data or [])):
        return True
    try:
        prev = svc.table(_TABLE).select("id,previous_slugs").contains("previous_slugs", [slug]).limit(5).execute()
    except Exception as exc:  # noqa: BLE001 - migration 0018 not applied yet
        _log.debug("previous_slugs lookup skipped: %s", exc)
        return False
    return any(slug in (r.get("previous_slugs") or []) and r.get("id") != exclude_id for r in (prev.data or []))


def _numbered(slug: str, n: int) -> str:
    stem = slug[: -len(SLUG_SUFFIX)] if slug.endswith(SLUG_SUFFIX) else slug
    return f"{stem}-{n}{SLUG_SUFFIX}"


def unique_slug(slug: str, *, exclude_id: Optional[str] = None) -> str:
    if not slug_taken(slug, exclude_id=exclude_id):
        return slug
    for n in range(2, 60):
        candidate = _numbered(slug, n)
        if not slug_taken(candidate, exclude_id=exclude_id):
            return candidate
    return _numbered(slug, int(uuid4().hex[:6], 16))


def resolve_admin_slug(raw: str, *, exclude_id: Optional[str] = None) -> str:
    """Validate an admin-chosen slug; SlugTaken carries a free alternative."""
    slug = normalize_slug(raw)
    if not is_valid_slug(slug):
        raise ValueError("slug_invalid")
    if slug_taken(slug, exclude_id=exclude_id):
        raise SlugTaken(unique_slug(slug, exclude_id=exclude_id))
    return slug


def _insert_with_slug(slug: str, row_without_slug: dict[str, Any]) -> dict[str, Any]:
    svc = get_service_client()
    last_exc: Optional[Exception] = None
    candidate = unique_slug(slug)
    for attempt in range(3):
        row = {**row_without_slug, "slug": candidate}
        try:
            try:
                res = svc.table(_TABLE).insert(row).execute()
            except Exception as exc:  # noqa: BLE001
                if not _is_missing_column(exc):
                    raise
                row = _without_seo(row)
                res = svc.table(_TABLE).insert(row).execute()
            data = res.data or [row]
            return data[0]
        except Exception as exc:  # noqa: BLE001 - retried below, or re-raised
            last_exc = exc
            if not _is_unique_violation(exc):
                raise
            candidate = _numbered(slug, attempt + 2 + int(uuid4().hex[:2], 16))
    raise RuntimeError("Could not generate a unique slug after 3 attempts.") from last_exc


def _update_row(post_id: str, update: dict[str, Any]) -> list[dict[str, Any]]:
    svc = get_service_client()
    try:
        res = svc.table(_TABLE).update(update).eq("id", post_id).execute()
    except Exception as exc:  # noqa: BLE001
        if not _is_missing_column(exc):
            raise
        res = svc.table(_TABLE).update(_without_seo(update)).eq("id", post_id).execute()
    return res.data or []


def is_webp(data: bytes) -> bool:
    return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def image_key(author_name: str, title: str) -> str:
    """blog/akashworldwide-creative-journey-indian-producer-blog-3f9a1c.webp: the
    file name itself describes the image (Google Images reads it)."""
    return f"blog/{build_slug(author_name, title)}-{uuid4().hex[:6]}.webp"


async def save_blog_image(file: UploadFile, *, author_name: str = "", title: str = "") -> str:
    """Validate + upload one cover image to R2, return its key.

    Shared by the artist (/blog/images) and admin (/admin/blog/images) upload
    endpoints so validation rules can't drift between the two trust
    boundaries, even though the routes themselves stay separate.
    """
    if not settings.r2_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="R2 storage is not configured.",
        )
    if file.content_type not in (WEBP_CONTENT_TYPE, "application/octet-stream", None, ""):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=WEBP_ONLY_MESSAGE)
    data = await file.read()
    if len(data) > MAX_IMAGE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File size must not exceed 5 MB.",
        )
    if not is_webp(data):
        # A renamed .jpg/.png still fails here: the bytes decide, not the name.
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=WEBP_ONLY_MESSAGE)
    key = image_key(author_name, title)
    try:
        await run_in_threadpool(upload_bytes, key, data, WEBP_CONTENT_TYPE)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Image upload to R2 failed: {exc}",
        ) from exc
    return key


# --- Row -> response mapping ------------------------------------------------

_TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")


# Mirrors the inline syntax of the frontend's src/lib/blogBody.js.
_IMAGE_LINE_RE = re.compile(r"^\s*!\[[^\]]*\]\([^)]*\)\s*$")
_LINK_RE = re.compile(r'\[([^\]\n]+)\]\((?:[^()\s]|\([^()\s]*\))+(?:\s+"nofollow")?\)')
_INLINE_TAG_RE = re.compile(r"</?(?:strong|b|em|i|u)>|<a\s[^<>]*>|</a>", re.IGNORECASE)
_ITALIC_RE = re.compile(r"(?<![\w*])\*(?!\*)([^*\s](?:[^*\n]*?[^*\s])?)\*(?![\w*])")


def plain_text(body: str) -> str:
    """Strip the blog's markdown subset (headings, lists, tables, emphasis,
    links, images) so excerpts and meta descriptions read as prose."""
    lines = []
    for line in (body or "").splitlines():
        if _TABLE_SEPARATOR_RE.match(line) or _IMAGE_LINE_RE.match(line):
            continue
        line = re.sub(r"^\s*#{1,6}\s+", "", line)
        line = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s+", "", line)
        line = line.strip().strip("|").replace("|", " · ")
        lines.append(line)
    text = _LINK_RE.sub(r"\1", " ".join(lines))
    text = _INLINE_TAG_RE.sub("", text).replace("**", "")
    text = _ITALIC_RE.sub(r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def _make_excerpt(text: str, limit: int = 140) -> str:
    text = plain_text(text)
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0] + "…"


def to_summary(row: dict[str, Any]) -> dict[str, Any]:
    cover_keys = row.get("cover_image_keys") or []
    return {
        "id": row["id"],
        "slug": row["slug"],
        "title": row.get("final_title") or row.get("original_title") or "",
        "category": row["category"],
        "author_type": row["author_type"],
        "author_name": row.get("author_name") or "",
        "cover_image_key": cover_keys[0] if cover_keys else None,
        "excerpt": _make_excerpt(row.get("final_body") or row.get("original_body") or ""),
        "is_featured": bool(row.get("is_featured")),
        "is_popular": bool(row.get("is_popular")),
        "published_at": row.get("published_at"),
        "updated_at": row.get("updated_at"),
    }


def to_detail(row: dict[str, Any]) -> dict[str, Any]:
    return {
        **to_summary(row),
        "body": row.get("final_body") or row.get("original_body") or "",
        "cover_image_keys": row.get("cover_image_keys") or [],
        "focus_keyword": row.get("focus_keyword") or None,
        "meta_description": row.get("meta_description") or None,
        "image_alt": row.get("image_alt") or None,
        "updated_at": row.get("updated_at"),
    }


def to_admin(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "slug": row["slug"],
        "author_type": row["author_type"],
        "author_email": row.get("author_email"),
        "author_name": row.get("author_name") or "",
        "category": row["category"],
        "status": row["status"],
        "original_title": row.get("original_title") or "",
        "original_body": row.get("original_body") or "",
        "final_title": row.get("final_title"),
        "final_body": row.get("final_body"),
        "cover_image_keys": row.get("cover_image_keys") or [],
        "admin_note": row.get("admin_note") or "",
        "is_featured": bool(row.get("is_featured")),
        "is_popular": bool(row.get("is_popular")),
        "focus_keyword": row.get("focus_keyword") or "",
        "meta_description": row.get("meta_description") or "",
        "image_alt": row.get("image_alt") or "",
        "previous_slugs": row.get("previous_slugs") or [],
        "reviewed_at": row.get("reviewed_at"),
        "published_at": row.get("published_at"),
        "updated_at": row.get("updated_at"),
        "created_at": row.get("created_at"),
    }


# --- Writes ------------------------------------------------------------

def create_pending_post(
    *,
    author_email: str,
    author_name: str,
    title: str,
    body: str,
    category: str,
    cover_image_key: str,
) -> dict[str, Any]:
    # Provisional slug: the admin settles the final one on approval.
    row = _insert_with_slug(
        build_slug(author_name, title),
        {
            "author_type": "artist",
            "author_email": author_email,
            "author_name": author_name,
            "category": category,
            "status": "pending",
            "original_title": title,
            "original_body": body,
            "cover_image_keys": [cover_image_key],
            "image_alt": default_image_alt(author_name, title),
        },
    )
    return to_detail(row)


TUNEFRY_AUTHOR = "Tunefry"


def default_image_alt(author_name: str, title: str) -> str:
    return f"{author_name} – {title}"[:200] if author_name else title[:200]


def _seo_update(
    *,
    focus_keyword: Optional[str],
    meta_description: Optional[str],
    image_alt: Optional[str],
) -> dict[str, Any]:
    update: dict[str, Any] = {}
    if focus_keyword is not None:
        update["focus_keyword"] = focus_keyword.strip()[:100] or None
    if meta_description is not None:
        update["meta_description"] = meta_description.strip()[:160] or None
    if image_alt is not None:
        update["image_alt"] = image_alt.strip()[:200] or None
    return update


def create_tunefry_post(
    *,
    final_title: str,
    final_body: str,
    category: str,
    cover_image_keys: list[str],
    slug: Optional[str] = None,
    focus_keyword: Optional[str] = None,
    meta_description: Optional[str] = None,
    image_alt: Optional[str] = None,
    publish_at: Optional[datetime] = None,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    published_at = publish_at.astimezone(timezone.utc).isoformat() if publish_at else now
    chosen = resolve_admin_slug(slug) if slug and slug.strip() else build_slug(TUNEFRY_AUTHOR, final_title)
    row = _insert_with_slug(
        chosen,
        {
            "author_type": "tunefry",
            "author_email": None,
            "author_name": TUNEFRY_AUTHOR,
            "category": category,
            "status": "approved",
            "original_title": final_title,
            "original_body": final_body,
            "final_title": final_title,
            "final_body": final_body,
            "cover_image_keys": cover_image_keys,
            "reviewed_at": now,
            "published_at": published_at,
            "image_alt": default_image_alt(TUNEFRY_AUTHOR, final_title),
            **_seo_update(focus_keyword=focus_keyword, meta_description=meta_description, image_alt=image_alt),
        },
    )
    return to_admin(row)


class ReviewError(ValueError):
    """Raised when an admin review request violates a required invariant."""


def _get_post_row(post_id: str) -> Optional[dict[str, Any]]:
    svc = get_service_client()
    res = svc.table(_TABLE).select("*").eq("id", post_id).limit(1).execute()
    rows = res.data or []
    return rows[0] if rows else None


def review_post(
    post_id: str,
    *,
    status_value: str,
    admin_note: str = "",
    final_title: Optional[str] = None,
    final_body: Optional[str] = None,
    slug: Optional[str] = None,
    confirm_slug_change: bool = False,
    focus_keyword: Optional[str] = None,
    meta_description: Optional[str] = None,
    image_alt: Optional[str] = None,
) -> dict[str, Any]:
    row = _get_post_row(post_id)
    if not row:
        raise ReviewError("not_found")

    update: dict[str, Any] = {
        "status": status_value,
        "admin_note": admin_note,
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
        **_seo_update(focus_keyword=focus_keyword, meta_description=meta_description, image_alt=image_alt),
    }
    if status_value == "approved":
        if not (final_title and final_title.strip()) or not (final_body and final_body.strip()):
            raise ReviewError("final_copy_required")
        update["final_title"] = final_title.strip()
        update["final_body"] = final_body.strip()
        update.update(_approval_slug(row, post_id, update["final_title"], slug, confirm_slug_change))
        update["published_at"] = row.get("published_at") if _is_live(row) else datetime.now(timezone.utc).isoformat()
    elif status_value == "declined":
        if not admin_note.strip():
            raise ReviewError("admin_note_required")
        if final_title is not None:
            update["final_title"] = final_title.strip() or None
        if final_body is not None:
            update["final_body"] = final_body.strip() or None

    updated = (_update_row(post_id, update) or [{**row, **update}])[0]
    return to_admin(updated)


def edit_post(
    post_id: str,
    *,
    final_title: str,
    final_body: str,
    category: str,
    cover_image_keys: list[str],
    slug: Optional[str] = None,
    confirm_slug_change: bool = False,
    focus_keyword: Optional[str] = None,
    meta_description: Optional[str] = None,
    image_alt: Optional[str] = None,
) -> dict[str, Any]:
    """Edit a PUBLISHED post in place. Unlike review_post this never changes
    status/published_at/flags, never notifies the artist, and can change the
    category and images. updated_at has no DB trigger, so it is set here (it
    feeds dateModified and the sitemap's <lastmod>)."""
    row = _get_post_row(post_id)
    if not row:
        raise ReviewError("not_found")
    if row.get("status") != "approved":
        raise ReviewError("not_editable")
    title = (final_title or "").strip()
    body = (final_body or "").strip()
    if not title or not body:
        raise ReviewError("final_copy_required")
    keys = list(cover_image_keys or [])
    if not 1 <= len(keys) <= 2 or any(not str(k).startswith("blog/") for k in keys):
        raise ReviewError("invalid_images")

    update: dict[str, Any] = {
        "final_title": title,
        "final_body": body,
        "category": category,
        "cover_image_keys": keys,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        **_seo_update(focus_keyword=focus_keyword, meta_description=meta_description, image_alt=image_alt),
        **_approval_slug(row, post_id, title, slug, confirm_slug_change),
    }
    updated = (_update_row(post_id, update) or [{**row, **update}])[0]

    # Blog image keys are unique per upload, never shared across rows.
    removed = [k for k in (row.get("cover_image_keys") or []) if k not in keys]
    if removed and settings.r2_enabled:
        try:
            delete_keys(removed)
        except Exception as exc:  # noqa: BLE001 - best-effort cleanup
            _log.warning("Could not delete replaced R2 keys for blog post %s: %s", post_id, exc)
    return to_admin(updated)


def _is_live(row: dict[str, Any]) -> bool:
    return row.get("status") == "approved" and bool(row.get("published_at"))


def _approval_slug(
    row: dict[str, Any],
    post_id: str,
    final_title: str,
    requested: Optional[str],
    confirm_change: bool,
) -> dict[str, Any]:
    """The admin decides the URL. A post that was never public gets a fresh
    artist-title-blog slug; a live post keeps its URL unless the admin
    explicitly confirms a change, and then the old slug keeps redirecting."""
    current = row.get("slug") or ""
    live = _is_live(row)
    if requested and requested.strip():
        # Legacy slugs ("title-a1b2c3") don't end in "-blog": normalising them
        # would look like a URL change, so compare the raw value first.
        if requested.strip() == current:
            return {}
        wanted = normalize_slug(requested)
        if wanted == current:
            return {}
        if live and not confirm_change:
            raise ReviewError("slug_change_needs_confirm")
        try:
            new_slug = resolve_admin_slug(wanted, exclude_id=post_id)
        except ValueError as exc:
            if isinstance(exc, SlugTaken):
                raise
            raise ReviewError("slug_invalid") from exc
    elif live:
        return {}
    else:
        new_slug = unique_slug(build_slug(row.get("author_name") or "", final_title), exclude_id=post_id)
        if new_slug == current:
            return {}
    out: dict[str, Any] = {"slug": new_slug}
    if live and current:
        previous = [s for s in (row.get("previous_slugs") or []) if s != new_slug]
        out["previous_slugs"] = [*previous, current]
    return out


def delete_post(post_id: str) -> None:
    row = _get_post_row(post_id)
    if not row:
        raise ReviewError("not_found")
    svc = get_service_client()
    svc.table(_TABLE).delete().eq("id", post_id).execute()
    if settings.r2_enabled:
        keys = row.get("cover_image_keys") or []
        if keys:
            try:
                delete_keys(keys)
            except Exception as exc:  # noqa: BLE001 - best-effort cleanup
                _log.warning("Could not delete R2 keys for blog post %s: %s", post_id, exc)


def set_flags(post_id: str, *, is_featured: Optional[bool], is_popular: Optional[bool]) -> dict[str, Any]:
    row = _get_post_row(post_id)
    if not row:
        raise ReviewError("not_found")
    if row.get("status") != "approved":
        raise ReviewError("not_approved")

    update: dict[str, Any] = {}
    if is_featured is not None:
        update["is_featured"] = is_featured
    if is_popular is not None:
        update["is_popular"] = is_popular
    if not update:
        return to_admin(row)

    svc = get_service_client()
    res = svc.table(_TABLE).update(update).eq("id", post_id).execute()
    updated = (res.data or [{**row, **update}])[0]
    return to_admin(updated)


# --- Reads ------------------------------------------------------------

def _visible(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop scheduled posts: approved, but `published_at` is still ahead.
    Every public read must go through this."""
    now = datetime.now(timezone.utc)
    return [
        r for r in rows
        if not r.get("published_at")
        or datetime.fromisoformat(str(r["published_at"]).replace("Z", "+00:00")) <= now
    ]

def list_public_posts(*, category: Optional[str], q: Optional[str] = None, page: int, per_page: int) -> dict[str, Any]:
    svc = get_service_client()
    per_page = max(1, min(per_page, 15))
    page = max(1, page)

    query = svc.table(_TABLE).select("*").eq("status", "approved")
    if category:
        query = query.eq("category", category)
    res = query.order("published_at", desc=True).execute()
    rows = _visible(res.data or [])

    if q and q.strip():
        term = q.strip().lower()

        def _matches(row: dict) -> bool:
            title = (row.get("final_title") or row.get("original_title") or "").lower()
            body = (row.get("final_body") or row.get("original_body") or "").lower()
            return term in title or term in body

        rows = [r for r in rows if _matches(r)]

    total = len(rows)
    total_pages = max(1, -(-total // per_page))
    offset = (page - 1) * per_page
    page_rows = rows[offset : offset + per_page]

    return {
        "posts": [to_summary(r) for r in page_rows],
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": total_pages,
    }


def list_live_post_dates() -> list[dict[str, Any]]:
    """Slug and dates of every post the public can open right now."""
    svc = get_service_client()
    res = svc.table(_TABLE).select("slug,published_at,updated_at").eq("status", "approved").execute()
    return _visible(res.data or [])


def get_post_by_slug(slug: str) -> Optional[dict[str, Any]]:
    svc = get_service_client()
    res = svc.table(_TABLE).select("*").eq("slug", slug).eq("status", "approved").limit(1).execute()
    rows = _visible(res.data or [])
    if rows:
        return to_detail(rows[0])
    # An old URL: the returned detail carries the current slug, and the
    # frontend's SSR answers with a 301 to it.
    try:
        prev = (
            svc.table(_TABLE).select("*").contains("previous_slugs", [slug])
            .eq("status", "approved").limit(1).execute()
        )
    except Exception as exc:  # noqa: BLE001 - migration 0018 not applied yet
        _log.debug("previous_slugs lookup skipped: %s", exc)
        return None
    moved = [r for r in _visible(prev.data or []) if slug in (r.get("previous_slugs") or [])]
    return to_detail(moved[0]) if moved else None


def list_related_posts(slug: str, *, limit: int = 6) -> list[dict[str, Any]]:
    svc = get_service_client()
    current_res = svc.table(_TABLE).select("id,category").eq("slug", slug).limit(1).execute()
    current_rows = current_res.data or []
    if not current_rows:
        return []
    category = current_rows[0]["category"]
    current_id = current_rows[0]["id"]

    res = (
        svc.table(_TABLE)
        .select("*")
        .eq("status", "approved")
        .eq("category", category)
        .order("published_at", desc=True)
        .execute()
    )
    related = [r for r in _visible(res.data or []) if r.get("id") != current_id]
    return [to_summary(r) for r in related[:limit]]


def list_my_posts(email: str, status_filter: Optional[str] = None) -> list[dict[str, Any]]:
    svc = get_service_client()
    q = svc.table(_TABLE).select("*").eq("author_email", email)
    if status_filter:
        q = q.eq("status", status_filter)
    res = q.order("created_at", desc=True).execute()
    return [to_summary(r) for r in (res.data or [])]


def list_admin_posts(author_type: str, status_filter: Optional[str] = None) -> list[dict[str, Any]]:
    svc = get_service_client()
    q = svc.table(_TABLE).select("*").eq("author_type", author_type)
    if status_filter:
        q = q.eq("status", status_filter)
    res = q.order("created_at", desc=True).execute()
    return [to_admin(r) for r in (res.data or [])]
