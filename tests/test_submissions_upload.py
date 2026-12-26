"""End-to-end contract tests for artist release submissions
(POST /submissions/song and /submissions/album) via FastAPI's TestClient.

Regression for: artists (e.g. a paid Single Artist account with 0 submissions)
saw "Submission failed" on every attempt. The frontend accepted a file whose
MIME type was valid even if its extension wasn't (e.g. a JPEG saved as .jfif),
but the backend validated on extension only and returned 400 every time — and
the frontend then hid the server's `detail` behind a generic message.

R2 and the DB insert are patched; auth is overridden. Nothing leaves the process.
"""

from __future__ import annotations

import io
import json
import unittest
from unittest.mock import PropertyMock, patch

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.r2_client import resolve_ext
from app.main import app
from app.modules.auth.dependencies import CurrentUser, get_current_user
from app.modules.billing.plans import Plan
from app.modules.submissions import router as sub_router

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 2048
WAV = b"RIFF" + b"0" * 4096


def _song_fields(**extra) -> dict:
    return {
        "song_title": "Badhta Kaanta",
        "submission_type": "new_song",
        "main_artists": json.dumps([{"name": "Alakh Niranjan"}]),
        **extra,
    }


class _Base(unittest.TestCase):
    plan = Plan.SINGLE_ARTIST
    sub_row = {"plan": "single-artist", "status": "active", "started_at": "2026-01-01T00:00:00+00:00"}

    def setUp(self):
        self.uploads: list[tuple[str, str, bytes]] = []
        self.saved: list[tuple[str, dict]] = []
        self.saved_users: list[CurrentUser] = []

        def fake_upload(key, fileobj, content_type):
            # Must receive a file object (streaming), never pre-read bytes.
            self.assertTrue(hasattr(fileobj, "read"), "upload must stream a file object")
            self.uploads.append((key, content_type, fileobj.read()))

        def fake_save(user, submission_type, data):
            self.saved.append((submission_type, data))
            self.saved_users.append(user)

        self._patches = [
            patch.object(sub_router, "upload_fileobj", side_effect=fake_upload),
            patch.object(sub_router, "_save", side_effect=fake_save),
            patch.object(Settings, "r2_enabled", new_callable=PropertyMock, return_value=True),
            # Hermetic: the live-plan lookup reads the subscription; never hit a real DB.
            patch.object(sub_router, "get_subscription", side_effect=lambda _uid: self.sub_row),
            patch.object(sub_router, "mark_consumed"),
            # The Free cap has its own tests (test_release_quota.py); unpatched it reads the DB.
            patch.object(sub_router, "assert_release_quota"),
        ]
        self.upload_mock = self._patches[0].start()
        for p in self._patches[1:]:
            p.start()
        app.dependency_overrides[get_current_user] = lambda: CurrentUser(
            id="u-premal", email="Artist@Example.com", role="authenticated",
            artist_name="Alakh Niranjan", plan=self.plan,
        )
        self.client = TestClient(app)

    def tearDown(self):
        app.dependency_overrides.pop(get_current_user, None)
        for p in self._patches:
            p.stop()

    def post_song(self, cover, audio, **fields):
        files = {}
        if cover:
            files["cover_art"] = cover
        if audio:
            files["audio_file"] = audio
        return self.client.post("/submissions/song", data=_song_fields(**fields), files=files)


class SongSubmissionTests(_Base):
    def test_happy_path_jpg_and_wav(self):
        resp = self.post_song(("cover.jpg", JPEG, "image/jpeg"), ("master.wav", WAV, "audio/wav"))
        self.assertEqual(resp.status_code, 201, resp.text)
        (sub_type, data), = self.saved
        self.assertEqual(sub_type, "new_song")
        self.assertRegex(data["cover_art_key"], r"^alakh_niranjan/badhta_kaanta_[0-9a-f]{8}/cover_art\.jpg$")
        self.assertRegex(data["audio_key"], r"^alakh_niranjan/badhta_kaanta_[0-9a-f]{8}/audio\.wav$")
        # Both files of one submission share a folder.
        self.assertEqual(data["cover_art_key"].rsplit("/", 1)[0], data["audio_key"].rsplit("/", 1)[0])
        self.assertEqual([u[2] for u in self.uploads], [JPEG, WAV])  # full bytes streamed
        self.assertEqual(data["main_artists"], [{"name": "Alakh Niranjan"}])

    def test_jfif_cover_is_accepted_and_normalised(self):
        # The bug: 400 on every retry before the fix.
        resp = self.post_song(("cover.jfif", JPEG, "image/jpeg"), ("master.wav", WAV, "audio/wav"))
        self.assertEqual(resp.status_code, 201, resp.text)
        key = self.saved[0][1]["cover_art_key"]
        self.assertTrue(key.endswith("/cover_art.jpg"), key)
        self.assertEqual(self.uploads[0][1], "image/jpeg")

    def test_extensionless_audio_with_valid_mime_is_accepted(self):
        resp = self.post_song(("cover.png", JPEG, "image/png"), ("my master", WAV, "audio/x-wav"))
        self.assertEqual(resp.status_code, 201, resp.text)
        self.assertTrue(self.saved[0][1]["audio_key"].endswith("/audio.wav"))

    def test_uppercase_extension_is_accepted(self):
        resp = self.post_song(("COVER.JPG", JPEG, "image/jpeg"), ("MASTER.FLAC", WAV, "audio/flac"))
        self.assertEqual(resp.status_code, 201, resp.text)
        self.assertTrue(self.saved[0][1]["audio_key"].endswith("/audio.flac"))

    def test_bad_cover_type_is_400_with_clear_detail_and_nothing_uploaded(self):
        with self.assertLogs(sub_router._log, "WARNING") as logs:
            resp = self.post_song(("cover.webp", JPEG, "image/webp"), ("master.wav", WAV, "audio/wav"))
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Cover art must be a JPEG or PNG image", resp.json()["detail"])
        self.assertIn("cover.webp", resp.json()["detail"])
        self.assertEqual(self.uploads, [])
        self.assertEqual(self.saved, [])
        self.assertIn("user=artist@example.com", logs.output[0])

    def test_bad_audio_type_uploads_nothing_not_even_the_valid_cover(self):
        resp = self.post_song(("cover.jpg", JPEG, "image/jpeg"), ("song.m4a", WAV, "audio/x-m4a"))
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Audio must be a WAV, MP3, or FLAC file", resp.json()["detail"])
        self.assertEqual(self.uploads, [], "no orphaned cover must be uploaded")

    def test_empty_file_is_400(self):
        resp = self.post_song(("cover.jpg", JPEG, "image/jpeg"), ("master.wav", b"", "audio/wav"))
        self.assertEqual(resp.status_code, 400)
        self.assertIn("empty", resp.json()["detail"])
        self.assertEqual(self.saved, [])

    def test_r2_failure_is_502_with_detail_and_no_row_saved(self):
        self.upload_mock.side_effect = RuntimeError("R2 down")
        resp = self.post_song(("cover.jpg", JPEG, "image/jpeg"), ("master.wav", WAV, "audio/wav"))
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.json()["detail"], "Cover art upload failed. Please try again.")
        self.assertEqual(self.saved, [])

    def test_large_file_streams_without_error(self):
        big = b"RIFF" + b"\0" * (12 * 1024 * 1024)  # > spool threshold → on-disk temp file
        resp = self.post_song(("cover.jpg", JPEG, "image/jpeg"), ("master.wav", big, "audio/wav"))
        self.assertEqual(resp.status_code, 201, resp.text)
        self.assertEqual(len(self.uploads[1][2]), len(big))

    def test_unauthenticated_is_401(self):
        app.dependency_overrides.pop(get_current_user, None)
        resp = self.post_song(("cover.jpg", JPEG, "image/jpeg"), ("master.wav", WAV, "audio/wav"))
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(self.uploads, [])


class AlbumSubmissionTests(_Base):
    def test_album_tracks_are_uploaded_and_injected_into_songs(self):
        songs = [{"title": "One"}, {"title": "Two"}]
        resp = self.client.post(
            "/submissions/album",
            data={"album_name": "My Album", "submission_type": "new_album", "songs": json.dumps(songs)},
            files={
                "cover_art": ("cover.jfif", JPEG, "image/jpeg"),
                "audio_1": ("one.wav", WAV, "audio/wav"),
                "audio_2": ("two.WAVE", WAV, "audio/wav"),
            },
        )
        self.assertEqual(resp.status_code, 201, resp.text)
        (sub_type, data), = self.saved
        self.assertEqual(sub_type, "new_album")
        self.assertTrue(data["songs"][0]["audio_key"].endswith("/track_01.wav"))
        self.assertTrue(data["songs"][1]["audio_key"].endswith("/track_02.wav"))
        self.assertEqual(data["audio_2_key"], data["songs"][1]["audio_key"])
        self.assertEqual(len(self.uploads), 3)

    def test_bad_track_rejects_whole_album_before_any_upload(self):
        resp = self.client.post(
            "/submissions/album",
            data={"album_name": "My Album", "submission_type": "new_album",
                  "songs": json.dumps([{"title": "One"}, {"title": "Two"}])},
            files={
                "cover_art": ("cover.jpg", JPEG, "image/jpeg"),
                "audio_1": ("one.wav", WAV, "audio/wav"),
                "audio_2": ("two.aac", WAV, "audio/aac"),
            },
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Track 2 audio", resp.json()["detail"])
        self.assertEqual(self.uploads, [])


class ResolveExtTests(unittest.TestCase):
    def test_cases(self):
        cases = [
            ("a.jpg", "image/jpeg", "cover", ".jpg"),
            ("a.JPEG", "", "cover", ".jpeg"),
            ("a.jfif", "image/jpeg", "cover", ".jpg"),
            ("a.jfif", "", "cover", ".jpg"),
            ("photo", "image/png", "cover", ".png"),
            ("a.webp", "image/webp", "cover", None),
            ("a.heic", "image/heic", "cover", None),
            ("a.wav", "audio/wav", "audio", ".wav"),
            ("a.wave", "", "audio", ".wav"),
            ("track", "audio/mpeg", "audio", ".mp3"),
            ("a.mp3", "application/octet-stream", "audio", ".mp3"),
            ("a.m4a", "audio/x-m4a", "audio", None),
            ("a.jpg", "image/jpeg", "audio", None),  # right format, wrong slot
            ("", None, "audio", None),
        ]
        for name, ct, kind, want in cases:
            with self.subTest(name=name, ct=ct, kind=kind):
                self.assertEqual(resolve_ext(name, ct, kind), want)


class SingleSongEndsAfterOneReleaseTests(_Base):
    """A Single Song plan covers one release; after it the user is simply on Free.
    Nothing is blocked: the next song is accepted as a Free-plan song."""

    plan = Plan.SINGLE_SONG
    sub_row = {"plan": "single-song", "status": "active", "started_at": "2026-01-01T00:00:00+00:00"}

    def _post(self):
        return self.post_song(("c.jpg", JPEG, "image/jpeg"), ("a.wav", WAV, "audio/wav"))

    def test_first_release_is_accepted_tagged_single_song_and_consumes_the_plan(self):
        resp = self._post()
        self.assertEqual(resp.status_code, 201, resp.text)
        self.assertEqual(self.saved_users[-1].plan, Plan.SINGLE_SONG)
        sub_router.mark_consumed.assert_called_once_with("u-premal")

    def test_next_release_is_accepted_as_a_free_plan_song_not_blocked(self):
        # Row after consumption: status flipped to expired. JWT may still say single-song.
        self.sub_row = {"plan": "single-song", "status": "expired", "started_at": "2026-01-01T00:00:00+00:00"}
        resp = self._post()
        self.assertEqual(resp.status_code, 201, resp.text)
        self.assertEqual(self.saved_users[-1].plan, Plan.FREE)
        self.upload_mock.assert_called()  # files were uploaded: nothing blocked it

    def test_album_is_tagged_with_the_live_plan_too(self):
        resp = self.client.post("/submissions/album", data={"album_name": "X", "submission_type": "new_album"})
        self.assertEqual(resp.status_code, 201, resp.text)
        self.assertEqual(self.saved_users[-1].plan, Plan.SINGLE_SONG)


class FreeAndPaidPlansAreNeverCappedTests(_Base):
    def test_free_user_is_accepted_and_nothing_is_consumed(self):
        self.sub_row = {"plan": "free", "status": "active", "started_at": "2026-12-01T00:00:00+00:00"}
        for _ in range(12):  # well past the 10 that an earlier build wrongly capped
            resp = self.post_song(("c.jpg", JPEG, "image/jpeg"), ("a.wav", WAV, "audio/wav"))
            self.assertEqual(resp.status_code, 201, resp.text)
        self.assertEqual(self.saved_users[-1].plan, Plan.FREE)
        sub_router.mark_consumed.assert_not_called()

    def test_paid_plan_is_never_consumed(self):
        resp = self.post_song(("c.jpg", JPEG, "image/jpeg"), ("a.wav", WAV, "audio/wav"))
        self.assertEqual(resp.status_code, 201, resp.text)
        self.assertEqual(self.saved_users[-1].plan, Plan.SINGLE_ARTIST)
        sub_router.mark_consumed.assert_not_called()

    def test_expired_paid_plan_is_tagged_free(self):
        self.sub_row = {"plan": "single-artist", "status": "active",
                        "started_at": "2025-01-01T00:00:00+00:00", "expires_at": "2025-12-31T00:00:00+00:00"}
        resp = self.post_song(("c.jpg", JPEG, "image/jpeg"), ("a.wav", WAV, "audio/wav"))
        self.assertEqual(resp.status_code, 201, resp.text)
        self.assertEqual(self.saved_users[-1].plan, Plan.FREE)


if __name__ == "__main__":
    unittest.main()
