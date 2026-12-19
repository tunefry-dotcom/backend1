"""Release <-> song_stats title matching (pure) and the release-level rollups.

Title pairs are taken from real production data: artists type YouTube-style
promo titles, DSP reports carry the clean track name.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from app.modules.earnings import service as earnings_service
from app.modules.earnings.matching import match_titles, normalize_tokens
from tests.fakes import FakeClient, FakeQuery


def sub(sid, title=None, album=None, tracks=None, status="approved"):
    data = {}
    if title:
        data["song_title"] = title
    if album:
        data["album_name"] = album
    if tracks:
        data["songs"] = [{"song_title": t} for t in tracks]
    return {"id": sid, "submission_type": "new_album" if album else "new_song",
            "status": status, "data": data}


LUCKY = [
    sub("s-sachchai", "LUCKY THE RAPPER - SACHCHAI HINDI RAP SONG |"),
    sub("s-sachchai2", "LUCKY THE RAPPER - SACHCHAI 2  | HINDI RAP SONG |"),
    sub("s-sangharsh", "LUCKY THR RAPPER - SANGHARSH HINDI RAP SONG |"),
    sub("s-khal", "KHAL KHATAM || OFFICIAL MUSIC VIDEO || LUCKY X V MAN || 2026 DRILL RAP SONG"),
    sub("s-yaad", "LUCKY THE RAPPER - Yaad Karti Hai | Hindi Rap Song |"),
]


class NormalizeTests(unittest.TestCase):
    def test_brackets_and_punctuation_dropped(self):
        self.assertEqual(normalize_tokens("Sachchai [Explicit]"), ["SACHCHAI"])
        self.assertEqual(normalize_tokens("KHEL KHATAM (feat. V MAN)"), ["KHEL", "KHATAM"])
        self.assertEqual(normalize_tokens("  a--b || c "), ["A", "B", "C"])
        self.assertEqual(normalize_tokens(None), [])


class MatchTitlesTests(unittest.TestCase):
    def test_sachchai_and_sachchai_2_bind_to_different_releases(self):
        b, un = match_titles(["Sachchai", "SACHCHAI 2"], LUCKY)
        self.assertEqual(b["SACHCHAI 2"], "s-sachchai2")
        self.assertEqual(b["Sachchai"], "s-sachchai")
        self.assertEqual(un, [])

    def test_explicit_variant_title_matches_same_release_slot_once(self):
        # 'Sachchai [Explicit]' normalizes to 'SACHCHAI': only one slot is
        # free after 'SACHCHAI 2' binds, and a slot is consumed once bound.
        b, un = match_titles(["Sachchai", "Sachchai [Explicit]", "SACHCHAI 2"], LUCKY)
        bound = [t for t in b if b[t] == "s-sachchai"]
        self.assertEqual(len(bound), 1)
        self.assertEqual(len(un), 1)

    def test_clean_title_matches_noisy_submission(self):
        b, _ = match_titles(["SANGHARSH", "Yaad Karti Hai"], LUCKY)
        self.assertEqual(b["SANGHARSH"], "s-sangharsh")
        self.assertEqual(b["Yaad Karti Hai"], "s-yaad")

    def test_typo_stays_unmatched(self):
        # Stats say KHEL KHATAM, the submission typed KHAL KHATAM.
        b, un = match_titles(["KHEL KHATAM"], LUCKY)
        self.assertEqual(b, {})
        self.assertEqual(un, ["KHEL KHATAM"])

    def test_ambiguous_across_submissions_stays_unmatched(self):
        subs = [sub("a", "Tera Pyaar Official"), sub("b", "Tera Pyaar Remix")]
        b, un = match_titles(["Tera Pyaar"], subs)
        self.assertEqual(b, {})
        self.assertEqual(un, ["Tera Pyaar"])

    def test_album_tracks_bind_independently(self):
        album = sub("alb", album="All 4 you", tracks=["Fareeda", "Mahal", "Stereo Love", "Dil mangda"])
        b, un = match_titles(["Fareeda", "Mahal", "Stereo Love", "Dil mangda"], [album])
        self.assertEqual(set(b.values()), {"alb"})
        self.assertEqual(len(b), 4)
        self.assertEqual(un, [])


def _stat(title, streams, revenue, sid=None, group="Spotify", month="January", year=2026):
    return {"submission_id": sid, "song_title": title, "artist_name": "Lucky",
            "platform": group, "platform_group": group,
            "period_month": month, "period_year": year,
            "streams": streams, "revenue": revenue}


def _client(stats, subs):
    return FakeClient({"song_stats": FakeQuery(data=stats),
                       "submissions": FakeQuery(data=subs)})


class RollupTests(unittest.TestCase):
    def test_matched_plus_unmatched_equals_total_streams(self):
        stats = [
            _stat("Sachchai", 100, "1.50"),
            _stat("SACHCHAI 2", 50, "0.75", month="February"),
            _stat("KHEL KHATAM", 30, "0.30"),  # typo: unmatchable
        ]
        with patch.object(earnings_service, "get_service_client",
                          return_value=_client(stats, LUCKY)):
            out = earnings_service.get_release_rollups("lucky@example.com")
        by = {r["submission_id"]: r for r in out["releases"]}
        self.assertEqual(by["s-sachchai"]["streams"], 100)
        self.assertEqual(by["s-sachchai2"]["streams"], 50)
        self.assertEqual(out["unmatched_streams"], 30)
        self.assertEqual(sum(r["streams"] for r in out["releases"]) + out["unmatched_streams"], 180)

    def test_explicit_submission_id_is_honoured(self):
        stats = [_stat("Totally Different Name", 10, "1.00", sid="s-yaad")]
        with patch.object(earnings_service, "get_service_client",
                          return_value=_client(stats, LUCKY)):
            out = earnings_service.get_release_rollups("lucky@example.com")
        self.assertEqual(out["releases"][0]["submission_id"], "s-yaad")
        self.assertEqual(out["unmatched_streams"], 0)


class SongDetailTests(unittest.TestCase):
    def test_detail_resolves_by_title_with_month_names(self):
        stats = [
            _stat("Sachchai", 100, "1.50", month="October", year=2025),
            _stat("Sachchai", 40, "0.50", group="Facebook", month="November", year=2025),
            _stat("SACHCHAI 2", 999, "9.00"),
        ]
        with patch.object(earnings_service, "get_service_client",
                          return_value=_client(stats, LUCKY)):
            d = earnings_service.get_song_detail("lucky@example.com", "s-sachchai")
        self.assertEqual(d["reason"], "ok")
        self.assertEqual(d["total_streams"], 140)
        self.assertEqual(d["total_revenue"], 2.0)
        self.assertEqual([m["month"] for m in d["monthly"]], ["October", "November"])
        self.assertEqual(d["platforms"][0]["platform_group"], "Spotify")

    def test_pending_release_is_not_live(self):
        subs = [sub("p1", "Brand New Song", status="pending")]
        with patch.object(earnings_service, "get_service_client",
                          return_value=_client([], subs)):
            d = earnings_service.get_song_detail("lucky@example.com", "p1")
        self.assertEqual(d["reason"], "not_live")
        self.assertEqual(d["song_title"], "Brand New Song")

    def test_live_release_without_stats_is_no_match(self):
        subs = [sub("l1", "Live Song")]
        with patch.object(earnings_service, "get_service_client",
                          return_value=_client([_stat("Other", 5, "0.1")], subs)):
            d = earnings_service.get_song_detail("lucky@example.com", "l1")
        self.assertEqual(d["reason"], "no_match")

    def test_track_detail_by_exact_title(self):
        stats = [_stat("KHEL KHATAM", 30, "0.30"), _stat("Other", 5, "0.1")]
        with patch.object(earnings_service, "get_service_client",
                          return_value=_client(stats, LUCKY)):
            d = earnings_service.get_track_detail("lucky@example.com", "KHEL KHATAM")
        self.assertEqual(d["reason"], "ok")
        self.assertEqual(d["total_streams"], 30)


if __name__ == "__main__":
    unittest.main()
