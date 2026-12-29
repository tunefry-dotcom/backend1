"""Repeat uploads of a royalty report must never change or double an artist's money."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app.modules.admin import router as admin_router
from app.modules.earnings import service as earnings_service
from tests.fakes import FakeClient, FakeQuery
from tests.test_song_stats_import import _FakeUploadFile, _make_xlsx

EMAIL = "artist@example.com"
HEADER = ("Song", "Streams", "Revenue", "Month", "Year", "Platform")


def _saved(title="Tere Bina", streams=100, revenue=1.5, month="May", platform="Spotify"):
    return {"song_title": title, "artist_name": "Lalit", "submission_id": None, "platform": platform,
            "period_month": month, "period_year": 2026, "streams": streams, "revenue": revenue}


def _client(saved, rate="1"):
    return FakeClient({
        "fx_rate_settings": FakeQuery([{"usd_to_inr": rate}]),
        "song_stats": FakeQuery(saved),
        "artist_balances": FakeQuery([{"total_earned": "1.5", "total_withdrawn": "0", "available_balance": "1.5"}]),
    })


def _upload(client, rows, **kwargs):
    with patch.object(admin_router, "get_service_client", return_value=client), \
            patch.object(earnings_service, "get_service_client", return_value=client):
        return asyncio.run(admin_router.admin_import_song_stats(
            file=_FakeUploadFile("r.xlsx", _make_xlsx(HEADER, rows)), email=EMAIL, **kwargs))


SAME = ("Tere Bina", 100, "1.5", "May", 2026, "Spotify")


class ImportPreviewTests(unittest.TestCase):
    def _written(self, client):
        return getattr(client.table("song_stats"), "last_upsert", None)

    def test_same_file_again_is_recognised_and_writes_nothing(self):
        client = _client([_saved()])
        res = _upload(client, [SAME], preview=True)
        self.assertTrue(res["already_uploaded"])
        self.assertEqual(res["balance_before"], res["balance_after"])
        saved = _upload(client, [SAME])
        self.assertEqual((saved["imported"]["rows_written"], saved["imported"]["rows_same"]), (0, 1))
        self.assertIsNone(self._written(client))

    def test_preview_shows_changes_and_writes_nothing(self):
        client = _client([_saved()])
        res = _upload(client, [("Tere Bina", 120, "2", "May", 2026, "Spotify"),
                               ("Naya", 5, "1", "May", 2026, "Spotify")], preview=True)
        self.assertEqual((res["rows_new"], res["rows_changed"], res["rows_same"]), (1, 1, 0))
        self.assertEqual((res["changed"][0]["old_revenue"], res["changed"][0]["revenue"]), (1.5, 2.0))
        # 1.5 saved, replaced by 2 (not added), plus 1 new.
        self.assertEqual(res["balance_after"]["available_balance"], 3.0)
        self.assertEqual(res["months"], ["May 2026"])
        self.assertIsNone(self._written(client))
        self.assertFalse(hasattr(client.table("artist_balances"), "last_upsert"))

    def test_other_capitals_reuse_the_saved_spelling(self):
        client = _client([_saved()])
        _upload(client, [("TERE  bina", 120, "2", "May", 2026, "Spotify")])
        self.assertEqual([r["song_title"] for r in self._written(client)], ["Tere Bina"])
        client = _client([_saved()])
        _upload(client, [("tere bina", 9, "1", "June", 2026, "Spotify")])
        self.assertEqual([r["song_title"] for r in self._written(client)], ["Tere Bina"])

    def test_rows_past_the_first_thousand_are_seen(self):
        saved = [_saved(title=f"Song {i}") for i in range(1000)] + [_saved()]
        self.assertTrue(_upload(_client(saved), [SAME], preview=True)["already_uploaded"])

    def test_songs_missing_from_the_file_are_reported_not_removed(self):
        client = _client([_saved(), _saved("Purana", revenue=4), _saved("Old", month="April"),
                          _saved("Lump", platform="Legacy Import")])
        res = _upload(client, [SAME], preview=True)
        self.assertEqual(res["not_in_file"], {"rows": 1, "revenue": 4.0, "songs": ["Purana"]})
        _upload(client, [SAME])
        self.assertFalse(hasattr(client.table("song_stats"), "deleted"))

    def test_save_is_refused_when_data_moved_since_the_preview(self):
        rows = [("Tere Bina", 120, "2", "May", 2026, "Spotify")]
        token = _upload(_client([_saved()]), rows, preview=True)["fingerprint"]
        self.assertEqual(_upload(_client([_saved()]), rows, fingerprint=token)["imported"]["rows_changed"], 1)
        for moved in (_client([_saved(revenue=1.7)]), _client([_saved()], rate="2")):
            with self.assertRaises(HTTPException) as ctx:
                _upload(moved, rows, fingerprint=token)
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertIsNone(self._written(moved))


if __name__ == "__main__":
    unittest.main()
