"""billing/pricing.py: pure helpers, validation, cache + fallback behaviour."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from app.modules.billing import pricing
from app.modules.billing.plans import Plan
from tests.fakes import FakeClient, FakeQuery

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def row(name, start, end, prices=None, enabled=True):
    return {"id": name, "name": name, "enabled": enabled, "prices": prices or {"label": 6299},
            "starts_at": (NOW + timedelta(days=start)).isoformat(),
            "ends_at": (NOW + timedelta(days=end)).isoformat()}


class PickActiveOfferTests(unittest.TestCase):
    def test_none_when_no_window_covers_now(self):
        rows = [row("past", -5, -1), row("future", 1, 5), row("off", -1, 1, enabled=False)]
        self.assertIsNone(pricing.pick_active_offer(rows, NOW))

    def test_window_is_start_inclusive_end_exclusive(self):
        r = {**row("x", 0, 1), "starts_at": NOW.isoformat(), "ends_at": (NOW + timedelta(hours=1)).isoformat()}
        self.assertIsNotNone(pricing.pick_active_offer([r], NOW))
        self.assertIsNone(pricing.pick_active_offer([r], NOW + timedelta(hours=1)))

    def test_overlap_latest_start_wins(self):
        rows = [row("early", -5, 5), row("late", -1, 5)]
        self.assertEqual(pricing.pick_active_offer(rows, NOW)["name"], "late")

    def test_malformed_row_is_skipped(self):
        bad = {"id": "bad", "enabled": True, "starts_at": "nope", "ends_at": "nope"}
        self.assertEqual(pricing.pick_active_offer([bad, row("ok", -1, 1)], NOW)["name"], "ok")


class ParseDtTests(unittest.TestCase):
    def test_naive_rejected(self):
        with self.assertRaises(ValueError):
            pricing.parse_dt("2026-12-25T00:00:00")

    def test_ist_offset_converted_to_utc(self):
        self.assertEqual(pricing.parse_dt("2026-12-25T00:00:00+05:30"),
                         datetime(2026, 12, 24, 18, 30, tzinfo=timezone.utc))

    def test_z_suffix(self):
        self.assertEqual(pricing.parse_dt("2026-12-25T00:00:00Z").hour, 0)


class ValidateOfferTests(unittest.TestCase):
    LIST = pricing.default_list_prices()
    S, E = "2026-12-24T00:00:00+05:30", "2026-12-27T00:00:00+05:30"

    def ok(self, prices):
        return pricing.validate_offer(prices, self.LIST, self.S, self.E)

    def test_valid_and_blanks_dropped(self):
        cleaned, s, e = self.ok({"label": 6299, "starter": None, "single-song": ""})
        self.assertEqual(cleaned, {"label": 6299})
        self.assertLess(s, e)

    def test_rejections(self):
        for bad in ({"label": 6999}, {"label": 7500}, {"label": 0}, {"label": -5},
                    {"free": 0}, {"gold": 10}, {"label": "abc"}, {}, {"starter": None}):
            with self.assertRaises(ValueError, msg=bad):
                self.ok(bad)

    def test_end_must_follow_start(self):
        with self.assertRaises(ValueError):
            pricing.validate_offer({"label": 6299}, self.LIST, self.E, self.S)


class ValidateListPricesTests(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(pricing.validate_list_prices({"label": "7499"}), {"label": 7499})

    def test_rejections(self):
        for bad in ({"free": 5}, {"gold": 5}, {"label": 0}, {"label": "x"}, {}):
            with self.assertRaises(ValueError, msg=bad):
                pricing.validate_list_prices(bad)


class MathTests(unittest.TestCase):
    def test_pct_off_rounds(self):
        self.assertEqual(pricing.pct_off(6999, 6299), 10)
        self.assertEqual(pricing.pct_off(299, 299), 0)
        self.assertEqual(pricing.pct_off(0, 0), 0)


class CacheAndFallbackTests(unittest.TestCase):
    def setUp(self):
        pricing.invalidate()
        pricing._cache.update(plans=None, offers=None)
        self.addCleanup(lambda: (pricing.invalidate(), pricing._cache.update(plans=None, offers=None)))

    def _client(self, plans, offers):
        return FakeClient({"plan_pricing": FakeQuery(plans), "pricing_offers": FakeQuery(offers)})

    def test_reads_once_within_ttl_then_invalidate_rereads(self):
        client = self._client([{"plan": "label", "price_inr": 7000}], [])
        with mock.patch.object(pricing, "get_service_client", return_value=client) as g:
            self.assertEqual(pricing.list_price_inr(Plan.LABEL), 7000)
            self.assertEqual(pricing.list_price_inr(Plan.LABEL), 7000)
            self.assertEqual(g.call_count, 1)
            pricing.invalidate()
            pricing.list_price_inr(Plan.LABEL)
            self.assertEqual(g.call_count, 2)

    def test_db_error_falls_back_to_builtin_and_never_raises(self):
        with mock.patch.object(pricing, "get_service_client", side_effect=RuntimeError("table missing")):
            self.assertEqual(pricing.list_price_inr(Plan.LABEL), 6999)
            self.assertEqual(pricing.offer_pct(Plan.LABEL), 0)

    def test_db_error_after_good_read_serves_last_good_snapshot(self):
        client = self._client([{"plan": "label", "price_inr": 7000}], [])
        with mock.patch.object(pricing, "get_service_client", return_value=client):
            pricing.list_price_inr(Plan.LABEL)
        pricing.invalidate()
        with mock.patch.object(pricing, "get_service_client", side_effect=RuntimeError("down")):
            self.assertEqual(pricing.list_price_inr(Plan.LABEL), 7000)


class ValidateFeatsTests(unittest.TestCase):
    def test_cleans_and_trims(self):
        out = pricing.validate_feats([{"ck": "green", "text": "  100+ DSPs "}, {"ck": "cross", "text": "Content ID"}])
        self.assertEqual(out, [{"ck": "green", "text": "100+ DSPs"}, {"ck": "cross", "text": "Content ID"}])

    def test_empty_or_none_clears(self):
        self.assertEqual(pricing.validate_feats([]), [])
        self.assertEqual(pricing.validate_feats(None), [])

    def test_rejects_bad_mark_blank_text_long_text_and_too_many(self):
        for bad in (
            [{"ck": "purple", "text": "x"}],
            [{"ck": "green", "text": "   "}],
            [{"ck": "green", "text": "x" * 121}],
            [{"ck": "green", "text": "x"}] * 41,
            ["not a dict"],
        ):
            with self.assertRaises(ValueError):
                pricing.validate_feats(bad)
        with self.assertRaises(ValueError):
            pricing.validate_feats("nope")


class FeatsReadTests(unittest.TestCase):
    def setUp(self):
        pricing.invalidate()
        pricing._cache.update(plans=None, offers=None)
        self.addCleanup(lambda: (pricing.invalidate(), pricing._cache.update(plans=None, offers=None)))

    def test_saved_feats_are_returned_and_empty_means_shipped(self):
        saved = [{"ck": "green", "text": "Hello"}]
        client = FakeClient({
            "plan_pricing": FakeQuery([
                {"plan": "label", "price_inr": 6999, "feats": saved},
                {"plan": "starter", "price_inr": 999, "feats": None},
            ]),
            "pricing_offers": FakeQuery([]),
        })
        with mock.patch.object(pricing, "get_service_client", return_value=client):
            self.assertEqual(pricing.feats_for(Plan.LABEL), saved)
            self.assertIsNone(pricing.feats_for(Plan.STARTER))
            self.assertIsNone(pricing.feats_for(Plan.FREE))

    def test_missing_feats_column_keeps_prices_working(self):
        """Migration 0021 not run: selecting `feats` fails, prices must still be read."""
        class NoFeatsQuery(FakeQuery):
            def select(self, columns="*", *a, **k):
                self._cols = columns
                return super().select(columns, *a, **k)

            def execute(self):
                if "feats" in getattr(self, "_cols", ""):
                    raise RuntimeError("column plan_pricing.feats does not exist")
                return super().execute()

        client = FakeClient({
            "plan_pricing": NoFeatsQuery([{"plan": "label", "price_inr": 7000}]),
            "pricing_offers": FakeQuery([]),
        })
        with mock.patch.object(pricing, "get_service_client", return_value=client):
            self.assertEqual(pricing.list_price_inr(Plan.LABEL), 7000)
            self.assertIsNone(pricing.feats_for(Plan.LABEL))


if __name__ == "__main__":
    unittest.main()
