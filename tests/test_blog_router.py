"""Endpoint-contract tests for the Tunefry Daily blog routes — both the public
/blog/* router (app/modules/blog/router.py) and the admin /admin/blog/* routes
(app/modules/admin/router.py) — via FastAPI's TestClient. Auth and the
Supabase client are faked; app.modules.blog.ai.rewrite_article is patched to a
deterministic stub so no real OpenAI call is ever made."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.modules.admin import router as admin_router
from app.modules.auth.dependencies import CurrentUser, get_current_user
from app.modules.blog import ai as blog_ai
from app.modules.blog import credits as blog_credits
from app.modules.blog import service as blog_service
from tests.fakes import FakeClient, FakeQuery


class PublicBlogEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        app.dependency_overrides[get_current_user] = lambda: CurrentUser(
            id="user-1", email="artist@example.com", role="authenticated",
            artist_name="Artist Name",
        )

    def tearDown(self):
        app.dependency_overrides.pop(get_current_user, None)

    def test_categories_returns_the_fixed_four(self):
        resp = self.client.get("/blog/categories")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()), 4)

    def test_submit_without_credits_returns_402(self):
        fake = FakeClient({
            "blog_publish_credits": FakeQuery(
                data=[{"user_email": "artist@example.com", "free_article_used": True, "credits_remaining": 0}]
            ),
        })
        with patch.object(blog_credits, "get_service_client", return_value=fake):
            resp = self.client.post("/blog/submit", json={
                "title": "My Draft", "body": "Draft body", "category": "informative",
                "cover_image_key": "blog/cover.jpg",
            })
        self.assertEqual(resp.status_code, 402)

    def test_submit_with_free_article_available_succeeds(self):
        credits_client = FakeClient({"blog_publish_credits": FakeQuery(data=[])})
        db_row = {
            "id": "post-1", "slug": "my-draft-abc123", "category": "informative",
            "author_type": "artist", "author_name": "Artist Name",
            "original_title": "My Draft", "original_body": "Draft body",
            "cover_image_keys": ["blog/cover.jpg"], "is_featured": False, "is_popular": False,
        }
        posts_client = FakeClient({"blog_posts": FakeQuery(data=[db_row])})
        with patch.object(blog_credits, "get_service_client", return_value=credits_client), \
             patch.object(blog_service, "get_service_client", return_value=posts_client):
            resp = self.client.post("/blog/submit", json={
                "title": "My Draft", "body": "Draft body", "category": "informative",
                "cover_image_key": "blog/cover.jpg",
            })
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["title"], "My Draft")
        self.assertEqual(body["author_type"], "artist")

    def test_get_post_by_slug_404s_when_not_found_or_not_approved(self):
        fake = FakeClient({"blog_posts": FakeQuery(data=[])})
        with patch.object(blog_service, "get_service_client", return_value=fake):
            resp = self.client.get("/blog/posts/some-pending-slug")
        self.assertEqual(resp.status_code, 404)

    def test_requires_auth_for_submit(self):
        app.dependency_overrides.pop(get_current_user, None)
        resp = self.client.post("/blog/submit", json={
            "title": "T", "body": "B", "category": "informative", "cover_image_key": "blog/c.jpg",
        })
        self.assertEqual(resp.status_code, 401)


class AdminBlogEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self._prev_secret = settings.admin_secret
        settings.admin_secret = "test-admin-secret"
        self.headers = {"X-Admin-Secret": "test-admin-secret"}

    def tearDown(self):
        settings.admin_secret = self._prev_secret

    def test_wrong_secret_is_forbidden(self):
        resp = self.client.patch(
            "/admin/blog/p1",
            json={"status": "declined", "admin_note": "No"},
            headers={"X-Admin-Secret": "wrong"},
        )
        self.assertEqual(resp.status_code, 403)

    def test_decline_without_note_returns_400(self):
        row = {"id": "p1", "status": "pending", "author_email": "artist@example.com"}
        fake = FakeClient({"blog_posts": FakeQuery(data=[row])})
        with patch.object(blog_service, "get_service_client", return_value=fake):
            resp = self.client.patch(
                "/admin/blog/p1", json={"status": "declined", "admin_note": ""}, headers=self.headers,
            )
        self.assertEqual(resp.status_code, 400)

    def test_approve_without_final_copy_returns_400(self):
        row = {"id": "p1", "status": "pending", "author_email": "artist@example.com"}
        fake = FakeClient({"blog_posts": FakeQuery(data=[row])})
        with patch.object(blog_service, "get_service_client", return_value=fake):
            resp = self.client.patch(
                "/admin/blog/p1", json={"status": "approved", "admin_note": ""}, headers=self.headers,
            )
        self.assertEqual(resp.status_code, 400)

    def test_publish_at_in_the_past_or_without_offset_returns_422(self):
        payload = {"final_title": "T", "final_body": "B", "category": "informative",
                   "cover_image_keys": ["blog/a.webp"]}
        for publish_at in ("2020-01-01T10:00:00+05:30", "2099-01-01T10:00:00"):
            resp = self.client.post(
                "/admin/blog/tunefry", json={**payload, "publish_at": publish_at}, headers=self.headers,
            )
            self.assertEqual(resp.status_code, 422, publish_at)

    def test_approve_success_sets_published_at_and_notifies_artist(self):
        row = {
            "id": "p1", "status": "pending", "author_type": "artist", "author_email": "artist@example.com",
            "category": "informative", "slug": "s1", "cover_image_keys": [], "original_title": "Raw",
            "original_body": "Raw body", "admin_note": "",
        }
        blog_client = FakeClient({"blog_posts": FakeQuery(data=[row])})
        notif_client = FakeClient({"notifications": FakeQuery(data=[])})
        with patch.object(blog_service, "get_service_client", return_value=blog_client), \
             patch.object(admin_router, "get_service_client", return_value=notif_client):
            resp = self.client.patch(
                "/admin/blog/p1",
                json={"status": "approved", "final_title": "Edited", "final_body": "Edited body"},
                headers=self.headers,
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "approved")
        self.assertIsNotNone(body["published_at"])
        notified = notif_client.table("notifications").last_insert
        self.assertEqual(notified["recipient_email"], "artist@example.com")

    def test_rewrite_uses_patched_ai_stub_never_calls_real_openai(self):
        async def _stub_rewrite(title, body):
            return f"Rewritten: {title}", f"Rewritten: {body}"

        with patch.object(blog_ai, "rewrite_article", side_effect=_stub_rewrite):
            resp = self.client.post(
                "/admin/blog/rewrite",
                json={"title": "Raw Title", "body": "Raw body"},
                headers=self.headers,
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["title"], "Rewritten: Raw Title")
        self.assertEqual(body["body"], "Rewritten: Raw body")

    def test_enhance_returns_keyword_targeted_fields_and_retries_on_misses(self):
        good_body = (
            "As akashworldwide music producer, I started in Maynaguri.\n\n"
            "## How akashworldwide music producer work began\n\nText.\n\n## What comes next\n\n"
            + "word " * 250
        )
        attempts = [
            {"title": "Untargeted", "slug": "x", "focus_keyword": "", "meta_description": "", "body": "short"},
            {"title": "akashworldwide music producer journey", "slug": "akashworldwide-music-producer-journey",
             "focus_keyword": "", "meta_description": "akashworldwide music producer " + "m" * 115,
             "body": good_body},
        ]

        async def _fake_call(prompt, content):
            return attempts.pop(0)

        blog_client = FakeClient({"blog_posts": FakeQuery(data=[])})
        with patch.object(settings, "openai_api_key", "sk-test"), \
             patch.object(blog_ai, "_call_openai_json", side_effect=_fake_call), \
             patch.object(blog_service, "get_service_client", return_value=blog_client):
            resp = self.client.post(
                "/admin/blog/enhance",
                json={"title": "Raw", "body": "Raw body", "author_name": "akashworldwide",
                      "focus_keyword": "akashworldwide music producer"},
                headers=self.headers,
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["slug"], "akashworldwide-music-producer-journey-blog")
        self.assertEqual(body["focus_keyword"], "akashworldwide music producer")
        self.assertTrue(body["checks"]["keyword_in_title"])
        self.assertTrue(body["checks"]["keyword_in_first_sentence"])
        self.assertTrue(body["checks"]["h2_count"])
        self.assertEqual(attempts, [])  # the corrective retry ran

    def test_edit_published_artist_post_saves_without_notifying_the_artist(self):
        row = {
            "id": "p1", "status": "approved", "published_at": "2026-01-01T00:00:00+00:00",
            "author_type": "artist", "author_email": "artist@example.com", "author_name": "A",
            "category": "informative", "slug": "a-old-blog", "cover_image_keys": ["blog/a.webp"],
            "original_title": "Raw", "original_body": "Raw body", "admin_note": "",
        }
        blog_client = FakeClient({"blog_posts": FakeQuery(data=[row])})
        notif_client = FakeClient({"notifications": FakeQuery(data=[])})
        with patch.object(blog_service, "get_service_client", return_value=blog_client), \
             patch.object(admin_router, "get_service_client", return_value=notif_client):
            resp = self.client.patch(
                "/admin/blog/p1/edit",
                json={"final_title": "Edited", "final_body": "Edited body", "category": "success_story",
                      "cover_image_keys": ["blog/a.webp"], "meta_description": "m"},
                headers=self.headers,
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["final_title"], "Edited")
        self.assertEqual(body["category"], "success_story")
        self.assertEqual(body["status"], "approved")
        self.assertFalse(hasattr(notif_client.table("notifications"), "last_insert"))

    def test_edit_requires_the_admin_secret_and_a_published_post(self):
        payload = {"final_title": "T", "final_body": "B", "category": "informative",
                   "cover_image_keys": ["blog/a.webp"]}
        self.assertEqual(self.client.patch("/admin/blog/p1/edit", json=payload,
                                           headers={"X-Admin-Secret": "wrong"}).status_code, 403)
        fake = FakeClient({"blog_posts": FakeQuery(data=[{"id": "p1", "status": "pending"}])})
        with patch.object(blog_service, "get_service_client", return_value=fake):
            resp = self.client.patch("/admin/blog/p1/edit", json=payload, headers=self.headers)
        self.assertEqual(resp.status_code, 400)

    def test_slug_suggest_reports_clash(self):
        fake = FakeClient({"blog_posts": FakeQuery(data=[{"id": "p1", "slug": "a-song-blog"}])})
        with patch.object(blog_service, "get_service_client", return_value=fake):
            resp = self.client.get("/admin/blog/slug/suggest", params={"author_name": "A", "title": "Song"},
                                   headers=self.headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"slug": "a-song-blog", "available": False, "suggestion": "a-song-2-blog"})

    def test_approve_with_taken_slug_returns_409_with_suggestion(self):
        rows = [
            {"id": "p1", "status": "pending", "author_email": "a@example.com", "slug": "raw-blog",
             "category": "informative", "author_type": "artist"},
            {"id": "p2", "slug": "taken-blog"},
        ]
        fake = FakeClient({"blog_posts": FakeQuery(data=rows)})
        with patch.object(blog_service, "get_service_client", return_value=fake):
            resp = self.client.patch(
                "/admin/blog/p1",
                json={"status": "approved", "final_title": "T", "final_body": "B", "slug": "taken-blog"},
                headers=self.headers,
            )
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["detail"]["suggestion"], "taken-2-blog")


if __name__ == "__main__":
    unittest.main()
