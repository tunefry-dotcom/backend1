"""Artist reviews: Spotify link parsing, SEO slugs, publish rules, and the
public + admin endpoint contracts. Fully offline — Supabase, R2 and Spotify
are faked/patched."""

from __future__ import annotations

import io
import unittest
from unittest.mock import AsyncMock, patch

from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from app.core import spotify
from app.core.config import settings
from app.main import app
from app.modules.reviews import admin as reviews_admin
from app.modules.reviews import router as reviews_router
from app.modules.reviews import service as review_service
from tests.fakes import FakeClient, FakeQuery

TRACK_HTML = (
    '<html><head><meta property="og:title" content="Never Gonna Give You Up"/>'
    '<meta property="og:description" content="Rick Astley · Whenever You Need Somebody · Song · 1987"/>'
    '<meta property="og:image" content="https://i.scdn.co/image/abc"/></head></html>'
)
ARTIST_HTML = (
    '<meta property="og:title" content="Gold Doz &amp; Co"/>'
    '<meta property="og:description" content="Artist · 7.2M monthly listeners."/>'
    '<meta property="og:image" content="https://i.scdn.co/image/def"/>'
)
TRACK_ID = "4cOdK2wGLETKBW3PvgPWqT"
ARTIST_ID = "0gxyHStUsqpMadRV0Di1Qt"


class SpotifyParsingTests(unittest.TestCase):
    def test_track_and_artist_urls(self):
        self.assertEqual(spotify.parse_spotify_url(f"https://open.spotify.com/track/{TRACK_ID}?si=x").kind, "track")
        link = spotify.parse_spotify_url(f"open.spotify.com/intl-de/artist/{ARTIST_ID}")
        self.assertEqual((link.kind, link.id), ("artist", ARTIST_ID))
        self.assertEqual(spotify.parse_spotify_url(f"spotify:track:{TRACK_ID}").id, TRACK_ID)

    def test_rejects_other_hosts_and_kinds(self):
        for bad in (
            f"https://evil.example/track/{TRACK_ID}",
            f"https://open.spotify.com.evil.example/track/{TRACK_ID}",
            f"https://open.spotify.com/album/{TRACK_ID}",
            "https://open.spotify.com/track/short",
            "",
        ):
            with self.subTest(bad=bad), self.assertRaises(spotify.SpotifyError):
                spotify.parse_spotify_url(bad)

    def test_og_track_page(self):
        meta = spotify.parse_og_page(spotify.SpotifyLink("track", TRACK_ID), TRACK_HTML)
        self.assertEqual(meta.name, "Never Gonna Give You Up")
        self.assertEqual(meta.artist_name, "Rick Astley")
        self.assertEqual(meta.image_url, "https://i.scdn.co/image/abc")

    def test_og_artist_page_unescapes(self):
        meta = spotify.parse_og_page(spotify.SpotifyLink("artist", ARTIST_ID), ARTIST_HTML)
        self.assertEqual(meta.name, "Gold Doz & Co")
        self.assertEqual(meta.artist_name, "Gold Doz & Co")

    def test_image_host_allow_list(self):
        self.assertTrue(spotify._allowed_image_host("https://i.scdn.co/image/x"))
        self.assertTrue(spotify._allowed_image_host("https://image-cdn-ak.spotifycdn.com/image/x"))
        self.assertFalse(spotify._allowed_image_host("https://169.254.169.254/latest"))
        self.assertFalse(spotify._allowed_image_host("https://scdn.co.evil.example/x"))


class SlugAndRulesTests(unittest.TestCase):
    def test_slug_base(self):
        self.assertEqual(review_service.slug_base("Gold Doz"), "gold-doz-tunefry-review")
        self.assertEqual(review_service.slug_base("Béyoncé & Jay-Z!"), "beyonce-jay-z-tunefry-review")
        # Devanagari has no ASCII transliteration → falls back to the track name
        self.assertEqual(review_service.slug_base("कृष्णा", "Tere Bina"), "tere-bina-tunefry-review")
        self.assertRegex(review_service.slug_base("कृष्णा"), r"^artist-[0-9a-f]{8}-tunefry-review$")

    def test_unique_slug(self):
        base = "gold-doz-tunefry-review"
        self.assertEqual(review_service.unique_slug(base, set()), base)
        self.assertEqual(review_service.unique_slug(base, {base}), "gold-doz-2-tunefry-review")
        self.assertEqual(
            review_service.unique_slug(base, {base, "gold-doz-2-tunefry-review"}), "gold-doz-3-tunefry-review"
        )

    def test_video_ext(self):
        self.assertEqual(review_service.resolve_video_ext("clip.MP4", "application/octet-stream"), ".mp4")
        self.assertEqual(review_service.resolve_video_ext("clip", "video/quicktime"), ".mov")
        self.assertEqual(review_service.resolve_video_ext("clip.m4v", ""), ".mp4")
        self.assertIsNone(review_service.resolve_video_ext("clip.avi", "video/x-msvideo"))

    def test_publish_rules(self):
        showcase = {"kind": "showcase", "artist_name": "A", "cover_image_key": "reviews/a.jpg",
                    "video_key": "reviews/a.mp4", "review_text": "x" * 40}
        self.assertIsNone(review_service.publish_problem(showcase))
        self.assertIn("video", review_service.publish_problem({**showcase, "video_key": None}))
        self.assertIn("transcript", review_service.publish_problem({**showcase, "review_text": "short"}))
        quote = {"kind": "quote", "artist_name": "A", "review_text": "x" * 20}
        self.assertIsNone(review_service.publish_problem(quote))
        self.assertIn("artist name", review_service.publish_problem({**quote, "artist_name": " "}))

    def test_media_url(self):
        prev_pub, prev_base = settings.r2_public_base_url, settings.oauth_callback_base_url
        try:
            settings.r2_public_base_url = ""
            settings.oauth_callback_base_url = "https://api.tunefry.com"
            self.assertEqual(
                review_service.media_url("reviews/a-tunefry-review.mp4"),
                "https://api.tunefry.com/reviews/media/reviews/a-tunefry-review.mp4",
            )
            settings.r2_public_base_url = "https://media.tunefry.com/"
            self.assertEqual(
                review_service.media_url("reviews/a-tunefry-review.mp4"),
                "https://media.tunefry.com/reviews/a-tunefry-review.mp4",
            )
            self.assertEqual(review_service.media_url("https://i.scdn.co/x"), "https://i.scdn.co/x")
            self.assertEqual(review_service.media_url(None), "")
        finally:
            settings.r2_public_base_url, settings.oauth_callback_base_url = prev_pub, prev_base


def _row(**kw):
    base = {
        "id": "r1", "kind": "quote", "slug": "gold-doz-tunefry-review", "is_published": True,
        "sort_order": 0, "artist_name": "Gold Doz", "artist_spotify_url": f"https://open.spotify.com/artist/{ARTIST_ID}",
        "artist_image_key": "reviews/gold-doz-tunefry-review-spotify-profile.jpg",
        "review_text": "Tunefry made it easy to release my music.", "rating": 5,
    }
    return {**base, **kw}


class PublicEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_list_hides_unpublished_and_filters_kind(self):
        rows = [_row(), _row(id="r2", slug="hidden-tunefry-review", is_published=False),
                _row(id="r3", slug="s-tunefry-review", kind="showcase")]
        fake = FakeClient({"artist_reviews": FakeQuery(data=rows)})
        with patch.object(review_service, "get_service_client", return_value=fake):
            resp = self.client.get("/reviews?kind=quote")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([r["slug"] for r in resp.json()], ["gold-doz-tunefry-review"])
        self.assertNotIn("id", resp.json()[0])  # public shape never exposes admin fields

    def test_list_returns_empty_when_table_missing(self):
        class Boom(FakeQuery):
            def execute(self):
                raise RuntimeError("PGRST205 relation does not exist")
        fake = FakeClient({"artist_reviews": Boom()})
        with patch.object(review_service, "get_service_client", return_value=fake):
            resp = self.client.get("/reviews")
        self.assertEqual(resp.json(), [])

    def test_detail_404_for_unpublished(self):
        fake = FakeClient({"artist_reviews": FakeQuery(data=[_row(is_published=False)])})
        with patch.object(review_service, "get_service_client", return_value=fake):
            resp = self.client.get("/reviews/gold-doz-tunefry-review")
        self.assertEqual(resp.status_code, 404)

    def test_detail_ok(self):
        fake = FakeClient({"artist_reviews": FakeQuery(data=[_row()])})
        with patch.object(review_service, "get_service_client", return_value=fake):
            resp = self.client.get("/reviews/gold-doz-tunefry-review")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["artist_image_url"].endswith("gold-doz-tunefry-review-spotify-profile.jpg"))


class _Body:
    def __init__(self, data: bytes):
        self._data = data

    def iter_chunks(self, size):
        yield self._data

    def close(self):
        pass


class MediaProxyTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self._prev = (settings.r2_account_id, settings.r2_access_key_id, settings.r2_secret_access_key, settings.r2_bucket_name)
        settings.r2_account_id = settings.r2_access_key_id = settings.r2_secret_access_key = settings.r2_bucket_name = "x"

    def tearDown(self):
        (settings.r2_account_id, settings.r2_access_key_id, settings.r2_secret_access_key, settings.r2_bucket_name) = self._prev

    def test_rejects_non_review_keys(self):
        for key in ("home/a.jpg", "artist/song/audio.wav", "reviews/../secret"):
            with self.subTest(key=key):
                self.assertEqual(self.client.get(f"/reviews/media/{key}").status_code, 404)

    def test_range_passthrough_returns_206(self):
        captured = {}

        def fake_get(key, rng):
            captured["args"] = (key, rng)
            return {"Body": _Body(b"0123456789"), "ContentLength": 10, "ContentType": "video/mp4",
                    "ContentRange": "bytes 0-9/1000", "ETag": '"e"'}

        with patch.object(reviews_router, "get_object", side_effect=fake_get):
            resp = self.client.get("/reviews/media/reviews/a-tunefry-review.mp4", headers={"Range": "bytes=0-9"})
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(resp.content, b"0123456789")
        self.assertEqual(resp.headers["content-range"], "bytes 0-9/1000")
        self.assertEqual(resp.headers["accept-ranges"], "bytes")
        self.assertEqual(captured["args"], ("reviews/a-tunefry-review.mp4", "bytes=0-9"))

    def test_missing_object_404(self):
        err = ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        with patch.object(reviews_router, "get_object", side_effect=err):
            resp = self.client.get("/reviews/media/reviews/nope.mp4")
        self.assertEqual(resp.status_code, 404)


class AdminEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self._prev_secret = settings.admin_secret
        settings.admin_secret = "test-admin-secret"
        self.h = {"X-Admin-Secret": "test-admin-secret"}

    def tearDown(self):
        settings.admin_secret = self._prev_secret

    def test_requires_secret(self):
        self.assertEqual(self.client.get("/admin/reviews", headers={"X-Admin-Secret": "nope"}).status_code, 403)

    def test_create_showcase_generates_seo_slug_and_copies_cover(self):
        meta = spotify.SpotifyMeta("track", TRACK_ID, f"https://open.spotify.com/track/{TRACK_ID}",
                                   "Tere Bina", "Gold Doz", "https://i.scdn.co/image/abc")
        query = FakeQuery(data=[{"slug": "gold-doz-tunefry-review", "kind": "showcase", "sort_order": 3}])
        fake = FakeClient({"artist_reviews": query})
        with patch.object(review_service, "get_service_client", return_value=fake), \
             patch.object(reviews_admin.spotify, "fetch_meta", AsyncMock(return_value=meta)), \
             patch.object(reviews_admin, "_store_image", AsyncMock(side_effect=lambda url, key: key)):
            resp = self.client.post("/admin/reviews", headers=self.h, json={
                "kind": "showcase", "spotify_url": f"https://open.spotify.com/track/{TRACK_ID}",
                "genre": "Hip-Hop", "city": "Delhi",
            })
        self.assertEqual(resp.status_code, 201, resp.text)
        written = query.last_insert
        self.assertEqual(written["slug"], "gold-doz-2-tunefry-review")
        self.assertEqual(written["cover_image_key"], "reviews/gold-doz-2-tunefry-review.jpg")
        self.assertEqual(written["track_name"], "Tere Bina")
        self.assertEqual(written["sort_order"], 4)
        self.assertFalse(written["is_published"])

    def test_create_with_bad_link_is_422(self):
        fake = FakeClient({"artist_reviews": FakeQuery(data=[])})
        with patch.object(review_service, "get_service_client", return_value=fake):
            resp = self.client.post("/admin/reviews", headers=self.h, json={
                "kind": "quote", "spotify_url": f"https://open.spotify.com/track/{TRACK_ID}",
            })
        self.assertEqual(resp.status_code, 422)
        self.assertIn("artist profile", resp.json()["detail"])

    def test_publish_blocked_without_video(self):
        row = _row(kind="showcase", is_published=False, cover_image_key="reviews/x.jpg",
                   video_key=None, review_text="y" * 50)
        fake = FakeClient({"artist_reviews": FakeQuery(data=[row])})
        with patch.object(review_service, "get_service_client", return_value=fake):
            resp = self.client.patch("/admin/reviews/r1", headers=self.h, json={"is_published": True})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("video", resp.json()["detail"])

    def test_publish_sets_published_at(self):
        query = FakeQuery(data=[_row(is_published=False, published_at=None)])
        fake = FakeClient({"artist_reviews": query})
        with patch.object(review_service, "get_service_client", return_value=fake):
            resp = self.client.patch("/admin/reviews/r1", headers=self.h, json={"is_published": True})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(query.last_update["is_published"])
        self.assertIn("published_at", query.last_update)

    def test_video_upload_validation_and_seo_key(self):
        prev = (settings.r2_account_id, settings.r2_access_key_id, settings.r2_secret_access_key, settings.r2_bucket_name)
        settings.r2_account_id = settings.r2_access_key_id = settings.r2_secret_access_key = settings.r2_bucket_name = "x"
        try:
            query = FakeQuery(data=[_row(kind="showcase", video_key="reviews/gold-doz-tunefry-review.mov")])
            fake = FakeClient({"artist_reviews": query})
            with patch.object(review_service, "get_service_client", return_value=fake), \
                 patch.object(reviews_admin, "upload_fileobj") as up, \
                 patch.object(reviews_admin, "delete_keys") as dk:
                bad = self.client.post("/admin/reviews/r1/video", headers=self.h,
                                       files={"file": ("clip.avi", io.BytesIO(b"x"), "video/x-msvideo")})
                ok = self.client.post("/admin/reviews/r1/video", headers=self.h,
                                      files={"file": ("My Clip.MP4", io.BytesIO(b"data"), "video/mp4")},
                                      data={"duration_s": "41.6"})
            self.assertEqual(bad.status_code, 400)
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertEqual(up.call_args.args[0], "reviews/gold-doz-tunefry-review.mp4")
            self.assertEqual(query.last_update["video_duration_s"], 42)
            dk.assert_called_once_with(["reviews/gold-doz-tunefry-review.mov"])
        finally:
            (settings.r2_account_id, settings.r2_access_key_id, settings.r2_secret_access_key, settings.r2_bucket_name) = prev

    def test_delete_removes_owned_media_only(self):
        prev = (settings.r2_account_id, settings.r2_access_key_id, settings.r2_secret_access_key, settings.r2_bucket_name)
        settings.r2_account_id = settings.r2_access_key_id = settings.r2_secret_access_key = settings.r2_bucket_name = "x"
        try:
            row = _row(video_key="reviews/a.mp4", cover_image_key="https://i.scdn.co/fallback")
            fake = FakeClient({"artist_reviews": FakeQuery(data=[row])})
            with patch.object(review_service, "get_service_client", return_value=fake), \
                 patch.object(reviews_admin, "delete_keys") as dk:
                resp = self.client.delete("/admin/reviews/r1", headers=self.h)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(sorted(dk.call_args.args[0]),
                             ["reviews/a.mp4", "reviews/gold-doz-tunefry-review-spotify-profile.jpg"])
        finally:
            (settings.r2_account_id, settings.r2_access_key_id, settings.r2_secret_access_key, settings.r2_bucket_name) = prev


if __name__ == "__main__":
    unittest.main()
