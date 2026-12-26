"""IndexNow submissions: which URLs are sent, and what happens on failure.
Runs offline; no real Supabase or IndexNow calls."""

from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx

from app import main
from app.core import indexnow
from app.modules.blog import service as blog_service
from app.modules.indexing import service as indexing
from app.modules.reviews import service as reviews_service
from tests.fakes import FakeClient, FakeQuery

NOW = datetime.now(timezone.utc)
SINCE = NOW - timedelta(minutes=10)


def ago(**kw) -> str:
    return (NOW - timedelta(**kw)).isoformat()


class ChangedUrlsTests(unittest.TestCase):
    def urls(self, posts=(), reviews=()):
        client = FakeClient({
            "blog_posts": FakeQuery(data=list(posts)),
            reviews_service.TABLE: FakeQuery(data=list(reviews)),
        })
        with patch.object(blog_service, "get_service_client", return_value=client), \
             patch.object(reviews_service, "get_service_client", return_value=client):
            return indexing.changed_urls(SINCE, NOW)

    def test_new_and_edited_posts_are_included_and_old_ones_skipped(self):
        got = self.urls(posts=[
            {"slug": "new-blog", "published_at": ago(minutes=2), "updated_at": None},
            {"slug": "edited-blog", "published_at": ago(days=30), "updated_at": ago(minutes=2)},
            {"slug": "old-blog", "published_at": ago(days=30), "updated_at": ago(days=3)},
        ])
        self.assertEqual(got, [
            "https://www.tunefry.com/article/new-blog",
            "https://www.tunefry.com/article/edited-blog",
        ])

    def test_scheduled_post_is_held_back_even_if_just_edited(self):
        future = (NOW + timedelta(hours=1)).isoformat()
        self.assertEqual(self.urls(posts=[
            {"slug": "later-blog", "published_at": future, "updated_at": ago(minutes=2)},
        ]), [])

    def test_scheduled_post_is_sent_once_its_time_passes(self):
        got = self.urls(posts=[
            {"slug": "later-blog", "published_at": ago(minutes=1), "updated_at": ago(days=2)},
        ])
        self.assertEqual(got, ["https://www.tunefry.com/article/later-blog"])

    def test_only_published_reviews_are_included(self):
        row = {"kind": "quote", "published_at": ago(minutes=2), "updated_at": ago(minutes=2)}
        got = self.urls(reviews=[
            {**row, "slug": "live", "is_published": True},
            {**row, "slug": "draft", "is_published": False},
        ])
        self.assertEqual(got, ["https://www.tunefry.com/reviews/live"])


class SubmitTests(unittest.TestCase):
    def test_nothing_changed_makes_no_request(self):
        with patch.object(indexing, "changed_urls", return_value=[]), \
             patch.object(indexnow.httpx, "post") as post:
            self.assertEqual(indexing.submit_changes(SINCE, NOW), 0)
        post.assert_not_called()

    def test_lookback_is_capped(self):
        with patch.object(indexing, "changed_urls", return_value=[]) as changed:
            indexing.submit_changes(NOW - timedelta(days=9), NOW)
        changed.assert_called_once_with(NOW - indexing.MAX_LOOKBACK, NOW)

    def test_rejected_submission_raises(self):
        res = httpx.Response(403, request=httpx.Request("POST", "https://api.indexnow.org/indexnow"))
        with patch.object(indexnow.httpx, "post", return_value=res):
            with self.assertRaises(httpx.HTTPStatusError):
                indexnow.submit(["https://www.tunefry.com/"])


class LoopTests(unittest.TestCase):
    def test_failed_window_is_retried_then_moves_on(self):
        windows = []

        def fake_submit(since, now):
            windows.append((since, now))
            if len(windows) == 1:
                raise RuntimeError("down")
            return 1

        sleep = AsyncMock(side_effect=[None, None, asyncio.CancelledError])
        with patch.object(main, "submit_changes", fake_submit), patch.object(main.asyncio, "sleep", sleep):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(main._indexnow_submitter())
        self.assertEqual(windows[1][0], windows[0][0])  # retried from the same point
        self.assertEqual(windows[2][0], windows[1][1])  # success moved it forward


if __name__ == "__main__":
    unittest.main()
