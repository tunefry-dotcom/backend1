"""Unit tests for app.modules.blog.service — slug generation, row<->response
mapping, and the query/write helpers backing the Tunefry Daily blog feature.
Runs fully offline against tests.fakes; no real Supabase/R2 calls."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.modules.blog import service as blog_service
from tests.fakes import FakeClient, FakeQuery


class BuildSlugTests(unittest.TestCase):
    def test_artist_then_title_keywords_then_blog(self):
        slug = blog_service.build_slug(
            "akashworldwide",
            "akashworldwide : The Creative Journey of an Indian Multi-Genre Music Producer",
        )
        self.assertEqual(slug, "akashworldwide-creative-journey-indian-multi-genre-music-producer-blog")

    def test_long_titles_are_cut_at_a_word_boundary(self):
        slug = blog_service.build_slug("Artist", "word " * 60)
        self.assertLessEqual(len(slug), 75 + len("-blog"))
        self.assertTrue(slug.endswith("-word-blog"))

    def test_symbol_only_input_falls_back(self):
        self.assertEqual(blog_service.build_slug("", "!!!"), "tunefry-daily-blog")

    def test_non_latin_letters_are_transliterated(self):
        self.assertEqual(blog_service.build_slug("Beyoncé", "Café Sessions"), "beyonce-cafe-sessions-blog")

    def test_normalize_slug_adds_suffix_and_cleans(self):
        self.assertEqual(blog_service.normalize_slug("  My Custom URL!! "), "my-custom-url-blog")
        self.assertEqual(blog_service.normalize_slug("already-blog"), "already-blog")

    def test_is_valid_slug(self):
        self.assertTrue(blog_service.is_valid_slug("a-b-blog"))
        self.assertFalse(blog_service.is_valid_slug("A-b"))
        self.assertFalse(blog_service.is_valid_slug("a--b"))
        self.assertFalse(blog_service.is_valid_slug("x" * 91))


class UniqueSlugTests(unittest.TestCase):
    def test_free_slug_is_returned_as_is(self):
        client = FakeClient({"blog_posts": FakeQuery(data=[{"id": "p9", "slug": "other-blog"}])})
        with patch.object(blog_service, "get_service_client", return_value=client):
            self.assertEqual(blog_service.unique_slug("mine-blog"), "mine-blog")

    def test_clash_gets_numbered_before_the_suffix(self):
        rows = [{"id": "p1", "slug": "mine-blog"}, {"id": "p2", "slug": "mine-2-blog"}]
        client = FakeClient({"blog_posts": FakeQuery(data=rows)})
        with patch.object(blog_service, "get_service_client", return_value=client):
            self.assertEqual(blog_service.unique_slug("mine-blog"), "mine-3-blog")

    def test_own_row_does_not_count_as_a_clash(self):
        client = FakeClient({"blog_posts": FakeQuery(data=[{"id": "p1", "slug": "mine-blog"}])})
        with patch.object(blog_service, "get_service_client", return_value=client):
            self.assertEqual(blog_service.unique_slug("mine-blog", exclude_id="p1"), "mine-blog")

    def test_a_previous_slug_is_also_taken(self):
        rows = [{"id": "p1", "slug": "new-blog", "previous_slugs": ["old-blog"]}]
        client = FakeClient({"blog_posts": FakeQuery(data=rows)})
        with patch.object(blog_service, "get_service_client", return_value=client):
            self.assertTrue(blog_service.slug_taken("old-blog"))

    def test_resolve_admin_slug_raises_with_suggestion(self):
        client = FakeClient({"blog_posts": FakeQuery(data=[{"id": "p1", "slug": "mine-blog"}])})
        with patch.object(blog_service, "get_service_client", return_value=client):
            with self.assertRaises(blog_service.SlugTaken) as ctx:
                blog_service.resolve_admin_slug("mine")
        self.assertEqual(ctx.exception.suggestion, "mine-2-blog")


class ImageTests(unittest.TestCase):
    def test_webp_magic_bytes(self):
        self.assertTrue(blog_service.is_webp(b"RIFF\x00\x00\x00\x00WEBPVP8 "))
        self.assertFalse(blog_service.is_webp(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x00"))
        self.assertFalse(blog_service.is_webp(b"\xff\xd8\xff\xe0" + b"\x00" * 8))

    def test_image_key_is_seo_named(self):
        key = blog_service.image_key("akashworldwide", "The Creative Journey")
        self.assertRegex(key, r"^blog/akashworldwide-creative-journey-blog-[0-9a-f]{6}\.webp$")

    def test_renamed_png_is_rejected(self):
        import asyncio
        from io import BytesIO

        from fastapi import HTTPException, UploadFile
        from starlette.datastructures import Headers

        upload = UploadFile(file=BytesIO(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32), filename="cover.webp",
                            headers=Headers({"content-type": "image/webp"}))
        with patch.object(blog_service, "settings", SimpleNamespace(r2_enabled=True)):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(blog_service.save_blog_image(upload, author_name="A", title="T"))
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("WebP", ctx.exception.detail)

    def test_jpeg_content_type_is_rejected(self):
        import asyncio
        from io import BytesIO

        from fastapi import HTTPException, UploadFile
        from starlette.datastructures import Headers

        upload = UploadFile(file=BytesIO(b"\xff\xd8\xff" + b"\x00" * 32), filename="cover.jpg",
                            headers=Headers({"content-type": "image/jpeg"}))
        with patch.object(blog_service, "settings", SimpleNamespace(r2_enabled=True)):
            with self.assertRaises(HTTPException):
                asyncio.run(blog_service.save_blog_image(upload))


class PlainTextTests(unittest.TestCase):
    def test_strips_markdown_subset(self):
        body = "Intro **bold** line.\n\n## Heading\n\n- one\n- two\n\n| A | B |\n|---|---|\n| 1 | 2 |"
        text = blog_service.plain_text(body)
        self.assertNotIn("##", text)
        self.assertNotIn("**", text)
        self.assertNotIn("---", text)
        self.assertIn("Heading", text)
        self.assertIn("one two", text)

    def test_old_plain_posts_unchanged(self):
        self.assertEqual(blog_service.plain_text("Para one.\n\nPara two."), "Para one. Para two.")


class ResponseMappingTests(unittest.TestCase):
    def test_to_summary_prefers_final_title_over_original(self):
        row = {
            "id": "p1", "slug": "s1", "category": "informative", "author_type": "artist",
            "final_title": "Edited Title", "original_title": "Raw Title",
            "cover_image_keys": ["blog/a.jpg", "blog/b.jpg"],
        }
        summary = blog_service.to_summary(row)
        self.assertEqual(summary["title"], "Edited Title")
        self.assertEqual(summary["cover_image_key"], "blog/a.jpg")

    def test_to_summary_falls_back_to_original_title_when_unreviewed(self):
        row = {"id": "p1", "slug": "s1", "category": "informative", "author_type": "artist",
               "original_title": "Raw Title", "cover_image_keys": []}
        summary = blog_service.to_summary(row)
        self.assertEqual(summary["title"], "Raw Title")
        self.assertIsNone(summary["cover_image_key"])

    def test_to_detail_prefers_final_body(self):
        row = {"id": "p1", "slug": "s1", "category": "informative", "author_type": "artist",
               "final_body": "Edited body", "original_body": "Raw body", "cover_image_keys": []}
        self.assertEqual(blog_service.to_detail(row)["body"], "Edited body")

    def test_to_admin_exposes_both_original_and_final_copy(self):
        row = {
            "id": "p1", "slug": "s1", "author_type": "artist", "author_email": "a@example.com",
            "category": "informative", "status": "pending",
            "original_title": "Raw", "original_body": "Raw body",
            "cover_image_keys": [],
        }
        admin = blog_service.to_admin(row)
        self.assertEqual(admin["original_title"], "Raw")
        self.assertIsNone(admin["final_title"])
        self.assertEqual(admin["status"], "pending")


class CreatePendingPostTests(unittest.TestCase):
    def test_inserts_artist_authored_pending_row(self):
        # FakeQuery.insert() doesn't mutate _data (matches every other test's
        # treatment of insert as a write-only, non-echoing call) — so the
        # DB-assigned row (with its "id") must be pre-seeded to model what a
        # real insert().execute() would hand back.
        db_row = {"id": "post-1", "slug": "placeholder", "category": "song_release",
                  "author_type": "artist", "original_title": "My Draft",
                  "cover_image_keys": ["blog/cover.jpg"]}
        client = FakeClient({"blog_posts": FakeQuery(data=[db_row])})
        with patch.object(blog_service, "get_service_client", return_value=client):
            result = blog_service.create_pending_post(
                author_email="artist@example.com",
                author_name="Artist Name",
                title="My Draft",
                body="Draft body",
                category="song_release",
                cover_image_key="blog/cover.jpg",
            )
        self.assertEqual(result["title"], "My Draft")
        inserted = client.table("blog_posts").last_insert
        self.assertEqual(inserted["author_type"], "artist")
        self.assertEqual(inserted["status"], "pending")
        self.assertEqual(inserted["cover_image_keys"], ["blog/cover.jpg"])
        self.assertEqual(inserted["slug"], "artist-name-my-draft-blog")
        self.assertEqual(inserted["image_alt"], "Artist Name – My Draft")


class CreateTunefryPostTests(unittest.TestCase):
    def test_inserts_pre_approved_published_row_with_up_to_two_images(self):
        db_row = {"id": "post-2", "slug": "placeholder", "author_type": "tunefry",
                  "category": "informative", "status": "approved",
                  "cover_image_keys": ["blog/one.jpg", "blog/two.jpg"],
                  "published_at": "2026-10-01T00:00:00+00:00"}
        client = FakeClient({"blog_posts": FakeQuery(data=[db_row])})
        with patch.object(blog_service, "get_service_client", return_value=client):
            result = blog_service.create_tunefry_post(
                final_title="Tunefry Post",
                final_body="Body text",
                category="informative",
                cover_image_keys=["blog/one.jpg", "blog/two.jpg"],
            )
        self.assertEqual(result["status"], "approved")
        self.assertIsNotNone(result["published_at"])
        inserted = client.table("blog_posts").last_insert
        self.assertEqual(inserted["author_type"], "tunefry")
        self.assertEqual(inserted["cover_image_keys"], ["blog/one.jpg", "blog/two.jpg"])


class ScheduledPostTests(unittest.TestCase):
    ROW = {"id": "p-sched", "slug": "later-post", "author_type": "tunefry", "category": "informative",
           "status": "approved", "final_title": "Later", "final_body": "Body",
           "published_at": "2099-01-01T00:00:00+00:00", "previous_slugs": ["old-later-post"]}

    def _client(self, **over):
        return FakeClient({"blog_posts": FakeQuery(data=[{**self.ROW, **over}])})

    def test_future_post_is_hidden_from_every_public_read(self):
        with patch.object(blog_service, "get_service_client", return_value=self._client()):
            self.assertEqual(blog_service.list_public_posts(category=None, page=1, per_page=10)["total"], 0)
            self.assertIsNone(blog_service.get_post_by_slug("later-post"))
            self.assertIsNone(blog_service.get_post_by_slug("old-later-post"))
            self.assertEqual(blog_service.list_related_posts("later-post"), [])

    def test_post_shows_once_its_time_has_passed(self):
        client = self._client(published_at="2020-01-01T00:00:00+00:00")
        with patch.object(blog_service, "get_service_client", return_value=client):
            self.assertEqual(blog_service.list_public_posts(category=None, page=1, per_page=10)["total"], 1)
            self.assertIsNotNone(blog_service.get_post_by_slug("later-post"))


class ReviewPostTests(unittest.TestCase):
    def _client_with_row(self, row: dict) -> FakeClient:
        return FakeClient({"blog_posts": FakeQuery(data=[row])})

    def test_unknown_post_id_raises_not_found(self):
        client = FakeClient({"blog_posts": FakeQuery(data=[])})
        with patch.object(blog_service, "get_service_client", return_value=client):
            with self.assertRaises(blog_service.ReviewError) as ctx:
                blog_service.review_post("missing", status_value="approved", final_title="T", final_body="B")
        self.assertEqual(str(ctx.exception), "not_found")

    def test_approve_without_final_copy_raises(self):
        client = self._client_with_row({"id": "p1", "status": "pending"})
        with patch.object(blog_service, "get_service_client", return_value=client):
            with self.assertRaises(blog_service.ReviewError) as ctx:
                blog_service.review_post("p1", status_value="approved")
        self.assertEqual(str(ctx.exception), "final_copy_required")

    def test_decline_without_note_raises(self):
        client = self._client_with_row({"id": "p1", "status": "pending"})
        with patch.object(blog_service, "get_service_client", return_value=client):
            with self.assertRaises(blog_service.ReviewError) as ctx:
                blog_service.review_post("p1", status_value="declined", admin_note="")
        self.assertEqual(str(ctx.exception), "admin_note_required")

    def test_approve_success_sets_final_copy_and_published_at(self):
        client = self._client_with_row({"id": "p1", "status": "pending", "author_type": "artist",
                                         "category": "informative", "slug": "s1"})
        with patch.object(blog_service, "get_service_client", return_value=client):
            result = blog_service.review_post(
                "p1", status_value="approved", final_title="Edited", final_body="Edited body"
            )
        self.assertEqual(result["status"], "approved")
        self.assertEqual(result["final_title"], "Edited")
        self.assertIsNotNone(result["published_at"])

    def test_first_approval_regenerates_slug_from_final_title(self):
        client = self._client_with_row({"id": "p1", "status": "pending", "author_type": "artist",
                                         "author_name": "akashworldwide", "category": "informative",
                                         "slug": "raw-draft-blog"})
        with patch.object(blog_service, "get_service_client", return_value=client):
            result = blog_service.review_post("p1", status_value="approved",
                                              final_title="Music Producer Story", final_body="B")
        self.assertEqual(result["slug"], "akashworldwide-music-producer-story-blog")

    def test_admin_chosen_slug_wins(self):
        client = self._client_with_row({"id": "p1", "status": "pending", "author_type": "artist",
                                         "category": "informative", "slug": "raw-blog"})
        with patch.object(blog_service, "get_service_client", return_value=client):
            result = blog_service.review_post("p1", status_value="approved", final_title="T",
                                              final_body="B", slug="My Pick", focus_keyword="kw")
        self.assertEqual(result["slug"], "my-pick-blog")
        self.assertEqual(client.table("blog_posts").last_update["focus_keyword"], "kw")

    def test_live_post_keeps_slug_without_explicit_slug(self):
        row = {"id": "p1", "status": "approved", "published_at": "2026-01-01T00:00:00+00:00",
               "author_type": "artist", "author_name": "A", "category": "informative", "slug": "old-x1y2z3"}
        client = self._client_with_row(row)
        with patch.object(blog_service, "get_service_client", return_value=client):
            result = blog_service.review_post("p1", status_value="approved", final_title="New", final_body="B")
        self.assertEqual(result["slug"], "old-x1y2z3")
        self.assertEqual(result["published_at"], "2026-01-01T00:00:00+00:00")

    def test_live_post_slug_change_needs_confirm_then_keeps_old_slug(self):
        row = {"id": "p1", "status": "approved", "published_at": "2026-01-01T00:00:00+00:00",
               "author_type": "artist", "category": "informative", "slug": "old-x1y2z3"}
        client = self._client_with_row(row)
        with patch.object(blog_service, "get_service_client", return_value=client):
            with self.assertRaises(blog_service.ReviewError) as ctx:
                blog_service.review_post("p1", status_value="approved", final_title="T",
                                         final_body="B", slug="fresh")
            self.assertEqual(str(ctx.exception), "slug_change_needs_confirm")
            result = blog_service.review_post("p1", status_value="approved", final_title="T",
                                              final_body="B", slug="fresh", confirm_slug_change=True)
        self.assertEqual(result["slug"], "fresh-blog")
        self.assertEqual(result["previous_slugs"], ["old-x1y2z3"])

    def test_decline_success_records_note(self):
        client = self._client_with_row({"id": "p1", "status": "pending", "author_type": "artist",
                                         "category": "informative", "slug": "s1"})
        with patch.object(blog_service, "get_service_client", return_value=client):
            result = blog_service.review_post("p1", status_value="declined", admin_note="Not on-brand")
        self.assertEqual(result["status"], "declined")
        self.assertEqual(result["admin_note"], "Not on-brand")


class EditPostTests(unittest.TestCase):
    LIVE = {
        "id": "p1", "status": "approved", "published_at": "2026-01-01T00:00:00+00:00",
        "author_type": "tunefry", "author_name": "Tunefry", "category": "informative",
        "slug": "old-x1y2z3", "final_title": "Old", "final_body": "Old body",
        "cover_image_keys": ["blog/old-a.webp", "blog/old-b.webp"], "is_featured": True,
    }

    def _edit(self, row=None, **kw):
        client = FakeClient({"blog_posts": FakeQuery(data=[dict(row or self.LIVE)])})
        args = dict(final_title="New", final_body="New body", category="song_release",
                    cover_image_keys=["blog/old-a.webp"])
        args.update(kw)
        with patch.object(blog_service, "get_service_client", return_value=client), \
             patch.object(blog_service, "settings", SimpleNamespace(r2_enabled=True)), \
             patch.object(blog_service, "delete_keys") as deleted:
            result = blog_service.edit_post("p1", **args)
        return result, client, deleted

    def test_edits_in_place_and_stamps_updated_at(self):
        result, client, _ = self._edit()
        self.assertEqual(result["final_title"], "New")
        self.assertEqual(result["category"], "song_release")
        self.assertEqual(result["status"], "approved")
        self.assertEqual(result["published_at"], "2026-01-01T00:00:00+00:00")
        self.assertTrue(result["is_featured"])
        self.assertIsNotNone(result["updated_at"])
        update = client.table("blog_posts").last_update
        for untouched in ("status", "published_at", "is_featured", "author_name", "original_title"):
            self.assertNotIn(untouched, update)

    def test_url_is_kept_by_default_and_when_the_same_slug_is_sent(self):
        result, _, _ = self._edit()
        self.assertEqual(result["slug"], "old-x1y2z3")
        result, _, _ = self._edit(slug="old-x1y2z3")  # legacy slug (no -blog suffix) sent back unchanged
        self.assertEqual(result["slug"], "old-x1y2z3")
        self.assertEqual(result["previous_slugs"], [])

    def test_new_slug_needs_confirm_then_keeps_the_old_one_redirecting(self):
        with self.assertRaises(blog_service.ReviewError) as ctx:
            self._edit(slug="fresh")
        self.assertEqual(str(ctx.exception), "slug_change_needs_confirm")
        result, _, _ = self._edit(slug="fresh", confirm_slug_change=True)
        self.assertEqual(result["slug"], "fresh-blog")
        self.assertEqual(result["previous_slugs"], ["old-x1y2z3"])

    def test_removed_images_are_deleted_kept_ones_are_not(self):
        _, _, deleted = self._edit(cover_image_keys=["blog/old-a.webp", "blog/new-c.webp"])
        deleted.assert_called_once_with(["blog/old-b.webp"])
        _, _, deleted = self._edit(cover_image_keys=["blog/old-a.webp", "blog/old-b.webp"])
        deleted.assert_not_called()

    def test_only_published_posts_can_be_edited(self):
        for state in ("pending", "declined"):
            with self.assertRaises(blog_service.ReviewError) as ctx:
                self._edit({**self.LIVE, "status": state})
            self.assertEqual(str(ctx.exception), "not_editable")

    def test_validation(self):
        with self.assertRaises(blog_service.ReviewError) as ctx:
            self._edit(final_title="  ")
        self.assertEqual(str(ctx.exception), "final_copy_required")
        for keys in ([], ["x/evil.webp"], ["blog/a.webp", "blog/b.webp", "blog/c.webp"]):
            with self.assertRaises(blog_service.ReviewError) as ctx:
                self._edit(cover_image_keys=keys)
            self.assertEqual(str(ctx.exception), "invalid_images")

    def test_unknown_post(self):
        client = FakeClient({"blog_posts": FakeQuery(data=[])})
        with patch.object(blog_service, "get_service_client", return_value=client):
            with self.assertRaises(blog_service.ReviewError) as ctx:
                blog_service.edit_post("nope", final_title="T", final_body="B", category="informative",
                                       cover_image_keys=["blog/a.webp"])
        self.assertEqual(str(ctx.exception), "not_found")


class SetFlagsTests(unittest.TestCase):
    def test_unknown_post_raises_not_found(self):
        client = FakeClient({"blog_posts": FakeQuery(data=[])})
        with patch.object(blog_service, "get_service_client", return_value=client):
            with self.assertRaises(blog_service.ReviewError) as ctx:
                blog_service.set_flags("missing", is_featured=True, is_popular=None)
        self.assertEqual(str(ctx.exception), "not_found")

    def test_unapproved_post_raises_not_approved(self):
        client = FakeClient({"blog_posts": FakeQuery(data=[{"id": "p1", "status": "pending"}])})
        with patch.object(blog_service, "get_service_client", return_value=client):
            with self.assertRaises(blog_service.ReviewError) as ctx:
                blog_service.set_flags("p1", is_featured=True, is_popular=None)
        self.assertEqual(str(ctx.exception), "not_approved")

    def test_approved_post_flags_are_updated(self):
        row = {"id": "p1", "status": "approved", "author_type": "tunefry", "category": "informative",
               "slug": "s1", "cover_image_keys": []}
        client = FakeClient({"blog_posts": FakeQuery(data=[row])})
        with patch.object(blog_service, "get_service_client", return_value=client):
            result = blog_service.set_flags("p1", is_featured=True, is_popular=False)
        self.assertTrue(result["is_featured"])
        self.assertFalse(result["is_popular"])


class ListPublicPostsTests(unittest.TestCase):
    def test_pagination_math_over_a_flat_result_set(self):
        rows = [{"id": str(i), "slug": f"s{i}", "category": "informative", "author_type": "tunefry",
                 "cover_image_keys": []} for i in range(25)]
        client = FakeClient({"blog_posts": FakeQuery(data=rows)})
        with patch.object(blog_service, "get_service_client", return_value=client):
            page1 = blog_service.list_public_posts(category=None, page=1, per_page=10)
            page3 = blog_service.list_public_posts(category=None, page=3, per_page=10)
        self.assertEqual(page1["total"], 25)
        self.assertEqual(page1["total_pages"], 3)
        self.assertEqual(len(page1["posts"]), 10)
        self.assertEqual(len(page3["posts"]), 5)

    def test_per_page_is_capped_at_15(self):
        rows = [{"id": str(i), "slug": f"s{i}", "category": "informative", "author_type": "tunefry",
                 "cover_image_keys": []} for i in range(20)]
        client = FakeClient({"blog_posts": FakeQuery(data=rows)})
        with patch.object(blog_service, "get_service_client", return_value=client):
            result = blog_service.list_public_posts(category=None, page=1, per_page=999)
        self.assertEqual(result["per_page"], 15)
        self.assertEqual(len(result["posts"]), 15)


class GetPostBySlugTests(unittest.TestCase):
    def test_returns_detail_when_found(self):
        row = {"id": "p1", "slug": "my-post", "category": "informative", "author_type": "tunefry",
               "final_body": "Body", "cover_image_keys": ["blog/a.jpg"]}
        client = FakeClient({"blog_posts": FakeQuery(data=[row])})
        with patch.object(blog_service, "get_service_client", return_value=client):
            result = blog_service.get_post_by_slug("my-post")
        self.assertEqual(result["body"], "Body")

    def test_returns_none_when_not_found(self):
        client = FakeClient({"blog_posts": FakeQuery(data=[])})
        with patch.object(blog_service, "get_service_client", return_value=client):
            self.assertIsNone(blog_service.get_post_by_slug("missing"))


class ListRelatedPostsTests(unittest.TestCase):
    def test_excludes_current_post_and_respects_limit(self):
        # list_related_posts queries the same table twice; FakeClient caches
        # one FakeQuery per table name, so both calls see this same _data.
        # The current post must be first so current_rows[0] resolves to it.
        rows = [
            {"id": "current", "slug": "current-slug", "category": "informative", "author_type": "tunefry",
             "cover_image_keys": []},
            {"id": "r1", "slug": "r1", "category": "informative", "author_type": "tunefry", "cover_image_keys": []},
            {"id": "r2", "slug": "r2", "category": "informative", "author_type": "tunefry", "cover_image_keys": []},
            {"id": "r3", "slug": "r3", "category": "informative", "author_type": "tunefry", "cover_image_keys": []},
        ]
        client = FakeClient({"blog_posts": FakeQuery(data=rows)})
        with patch.object(blog_service, "get_service_client", return_value=client):
            related = blog_service.list_related_posts("current-slug", limit=2)
        self.assertEqual(len(related), 2)
        self.assertNotIn("current", [r["id"] for r in related])

    def test_unknown_slug_returns_empty_list(self):
        client = FakeClient({"blog_posts": FakeQuery(data=[])})
        with patch.object(blog_service, "get_service_client", return_value=client):
            self.assertEqual(blog_service.list_related_posts("missing"), [])


class ListMyPostsTests(unittest.TestCase):
    def test_maps_rows_to_summaries(self):
        rows = [{"id": "p1", "slug": "s1", "category": "informative", "author_type": "artist",
                 "cover_image_keys": []}]
        client = FakeClient({"blog_posts": FakeQuery(data=rows)})
        with patch.object(blog_service, "get_service_client", return_value=client):
            result = blog_service.list_my_posts("artist@example.com", status_filter="approved")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["id"], "p1")


class ListAdminPostsTests(unittest.TestCase):
    def test_maps_rows_to_admin_shape(self):
        rows = [{"id": "p1", "slug": "s1", "author_type": "artist", "category": "informative",
                 "status": "pending", "cover_image_keys": []}]
        client = FakeClient({"blog_posts": FakeQuery(data=rows)})
        with patch.object(blog_service, "get_service_client", return_value=client):
            result = blog_service.list_admin_posts("artist", status_filter="pending")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["status"], "pending")


class PlainTextTests(unittest.TestCase):
    def test_strips_every_editor_syntax(self):
        body = (
            "#### Head\n![cover alt](blog/a-blog-123abc.webp)\n"
            'A *slanted* **bold** <u>line</u> with [a link](https://x.com/a_(b) "nofollow") '
            'and <a href="/pricing">plans</a>.'
        )
        self.assertEqual(blog_service.plain_text(body), "Head A slanted bold line with a link and plans.")

    def test_leaves_stars_and_underscores_that_are_not_markup(self):
        self.assertEqual(blog_service.plain_text("period_month is 5*3*2"), "period_month is 5*3*2")


if __name__ == "__main__":
    unittest.main()
