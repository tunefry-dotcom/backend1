"""Finds public pages that changed recently and submits them to IndexNow.

Works on a time window instead of a hook on "publish", because a scheduled post
goes live when its published_at passes and nothing runs at that moment.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import quote

from app.core import indexnow
from app.modules.blog.service import list_live_post_dates
from app.modules.reviews.service import list_published

MAX_LOOKBACK = timedelta(hours=24)


def _in_window(value: Optional[str], since: datetime, now: datetime) -> bool:
    if not value:
        return False
    return since < datetime.fromisoformat(value.replace("Z", "+00:00")) <= now


def changed_urls(since: datetime, now: datetime) -> list[str]:
    """Live article and review URLs published or edited after `since`, up to `now`."""
    pages = [("article", p["slug"], p.get("published_at"), p.get("updated_at")) for p in list_live_post_dates()]
    pages += [("reviews", r.slug, r.published_at, r.updated_at) for r in list_published()]
    return [
        f"{indexnow.SITE_URL}/{section}/{quote(slug, safe='')}"
        for section, slug, published_at, updated_at in pages
        if slug and (_in_window(published_at, since, now) or _in_window(updated_at, since, now))
    ]


def submit_changes(since: datetime, now: datetime) -> int:
    """Submit what changed in the window and return how many URLs were sent.

    Raises on failure, so the caller keeps `since` and retries the same window.
    """
    urls = changed_urls(max(since, now - MAX_LOOKBACK), now)
    if urls:
        indexnow.submit(urls)
    return len(urls)
