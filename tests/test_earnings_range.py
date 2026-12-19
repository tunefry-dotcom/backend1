"""Trailing-N-month window on GET /earnings/me (?months=)."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from app.modules.earnings import service as earnings_service
from tests.fakes import FakeClient, FakeQuery


def row(month, year, streams, revenue, group="Spotify", title="Song A"):
    return {"submission_id": None, "song_title": title, "artist_name": "A",
            "platform": group, "platform_group": group,
            "period_month": month, "period_year": year,
            "streams": streams, "revenue": revenue}


def client(stats, referral=None):
    return FakeClient({
        "song_stats": FakeQuery(data=stats),
        "artist_balances": FakeQuery(data=[
            {"total_earned": "0", "total_withdrawn": "0", "available_balance": "0"}]),
        "referral_earnings": FakeQuery(data=referral or []),
    })


class WindowTests(unittest.TestCase):
    def test_window_anchors_to_latest_data_month_not_today(self):
        rows = [row("January", 2026, 1, "1"), row("May", 2026, 2, "1"),
                row("June", 2026, 4, "1"), row("July", 2026, 8, "1")]
        kept, period = earnings_service._window(rows, 3)
        self.assertEqual(sorted(r["streams"] for r in kept), [2, 4, 8])
        self.assertEqual(period["from"], {"month": "May", "year": 2026})
        self.assertEqual(period["to"], {"month": "July", "year": 2026})
        self.assertEqual(period["months"], 3)

    def test_window_crosses_year_boundary(self):
        rows = [row("November", 2025, 1, "1"), row("December", 2025, 2, "1"),
                row("January", 2026, 4, "1"), row("February", 2026, 8, "1")]
        kept, period = earnings_service._window(rows, 3)
        self.assertEqual(sorted(r["streams"] for r in kept), [2, 4, 8])
        self.assertEqual(period["from"], {"month": "December", "year": 2025})

    def test_window_with_no_parseable_rows(self):
        self.assertEqual(earnings_service._window([row("Smarch", 2026, 1, "1")], 3), ([], None))
        self.assertEqual(earnings_service._window([], 3), ([], None))

    def test_period_from_reflects_first_kept_month_when_data_is_sparse(self):
        rows = [row("April", 2026, 5, "1"), row("July", 2026, 9, "1")]
        _, period = earnings_service._window(rows, 6)
        self.assertEqual(period["from"], {"month": "April", "year": 2026})


class SummaryRangeTests(unittest.TestCase):
    def _summary(self, months, stats=None, referral=None):
        stats = stats or [row("January", 2026, 100, "10.00"),
                          row("June", 2026, 40, "4.00", group="Facebook"),
                          row("July", 2026, 60, "6.00")]
        with patch.object(earnings_service, "get_service_client",
                          return_value=client(stats, referral)):
            return earnings_service.get_earnings_summary("a@example.com", months)

    def test_all_time_unchanged_and_period_is_none(self):
        s = self._summary(None, referral=[{"amount": "5.00"}])
        self.assertEqual(s["total_streams"], 200)
        self.assertEqual(s["total_revenue"], 25.0)  # 20 song + 5 referral
        self.assertIsNone(s["period"])

    def test_filtered_view_limits_streams_platforms_and_drops_referral(self):
        s = self._summary(2, referral=[{"amount": "5.00"}])
        self.assertEqual(s["total_streams"], 100)       # June + July only
        self.assertEqual(s["total_revenue"], 10.0)       # royalties only, no referral
        self.assertEqual({p["platform_group"]: p["streams"] for p in s["platforms"]},
                         {"Spotify": 60, "Facebook": 40})
        self.assertEqual(s["period"]["to"], {"month": "July", "year": 2026})
        self.assertEqual(sum(m["streams"] for m in s["monthly"]), 100)

    def test_platform_streams_sum_to_total(self):
        s = self._summary(3)
        self.assertEqual(sum(p["streams"] for p in s["platforms"]), s["total_streams"])


if __name__ == "__main__":
    unittest.main()
