"""Admin-editable referral commission percentage (referrals.settings)."""

from __future__ import annotations

import unittest
from decimal import Decimal
from unittest.mock import patch

from app.modules.billing.plans import Plan
from app.modules.referrals import service as referrals_service
from app.modules.referrals import settings as rs
from tests.fakes import FakeClient, FakeQuery


class ParsePctTests(unittest.TestCase):
    def test_accepts_numbers_and_strings(self):
        self.assertEqual(rs.parse_pct(15), Decimal("15.00"))
        self.assertEqual(rs.parse_pct("12.5"), Decimal("12.50"))
        self.assertEqual(rs.parse_pct(0), Decimal("0.00"))
        self.assertEqual(rs.parse_pct(100), Decimal("100.00"))

    def test_rejects_out_of_range_and_garbage(self):
        for bad in (-1, 100.01, 101, "abc", "", None, "nan", "inf"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                rs.parse_pct(bad)


class CommissionReadTests(unittest.TestCase):
    def setUp(self):
        rs.reset_cache()

    def tearDown(self):
        rs.reset_cache()

    def test_reads_stored_value(self):
        client = FakeClient({"referral_settings": FakeQuery(data=[{"commission_pct": "15.00"}])})
        with patch.object(rs, "get_service_client", return_value=client):
            self.assertEqual(rs.commission_pct(), Decimal("15.00"))
            self.assertEqual(rs.commission_rate(), Decimal("0.15"))

    def test_empty_table_falls_back_to_ten(self):
        client = FakeClient({"referral_settings": FakeQuery(data=[])})
        with patch.object(rs, "get_service_client", return_value=client):
            self.assertEqual(rs.commission_pct(), Decimal("10"))

    def test_db_error_before_any_good_read_falls_back_to_ten(self):
        with patch.object(rs, "get_service_client", side_effect=RuntimeError("table missing")):
            self.assertEqual(rs.commission_pct(), Decimal("10"))

    def test_db_error_after_good_read_serves_last_known_value(self):
        client = FakeClient({"referral_settings": FakeQuery(data=[{"commission_pct": "20"}])})
        with patch.object(rs, "get_service_client", return_value=client):
            self.assertEqual(rs.commission_pct(), Decimal("20.00"))
        rs._cache["at"] = 0.0  # expire the TTL
        with patch.object(rs, "get_service_client", side_effect=RuntimeError("blip")):
            self.assertEqual(rs.commission_pct(), Decimal("20.00"))

    def test_set_refreshes_cache_immediately(self):
        client = FakeClient({"referral_settings": FakeQuery(data=[{"commission_pct": "10"}])})
        with patch.object(rs, "get_service_client", return_value=client):
            self.assertEqual(rs.set_commission_pct("25"), Decimal("25.00"))
            self.assertEqual(rs.commission_pct(), Decimal("25.00"))
        self.assertEqual(client.table("referral_settings").last_upsert["commission_pct"], "25.00")

    def test_set_rejects_bad_input_without_writing(self):
        client = FakeClient({"referral_settings": FakeQuery()})
        with patch.object(rs, "get_service_client", return_value=client):
            with self.assertRaises(ValueError):
                rs.set_commission_pct(250)
        self.assertFalse(hasattr(client.table("referral_settings"), "last_upsert"))


class CreditUsesConfiguredPctTests(unittest.TestCase):
    def _credit(self, pct):
        client = FakeClient({
            "referrals": FakeQuery(data=[{"referrer_user_id": "r1"}]),
            "referral_earnings": FakeQuery(),
        })
        client.auth.admin.register_email("r1", "ref@example.com")
        with patch.object(referrals_service, "get_service_client", return_value=client), \
             patch.object(referrals_service, "recompute_balance"), \
             patch.object(referrals_service.referral_settings, "commission_rate", return_value=pct / Decimal(100)):
            referrals_service.credit_referral(
                referred_user_id="u1", plan=Plan.SINGLE_ARTIST, source="payment", amount_paid_inr=1000,
            )
        return Decimal(client.table("referral_earnings").last_insert["amount"])

    def test_fifteen_percent(self):
        self.assertEqual(self._credit(Decimal("15")), Decimal("150"))

    def test_zero_percent_credits_nothing(self):
        client = FakeClient({"referrals": FakeQuery(data=[{"referrer_user_id": "r1"}]), "referral_earnings": FakeQuery()})
        with patch.object(referrals_service, "get_service_client", return_value=client), \
             patch.object(referrals_service, "recompute_balance") as rb, \
             patch.object(referrals_service.referral_settings, "commission_rate", return_value=Decimal("0")):
            referrals_service.credit_referral(referred_user_id="u1", plan=Plan.SINGLE_ARTIST, source="payment")
        rb.assert_not_called()
        self.assertFalse(hasattr(client.table("referral_earnings"), "last_insert"))


if __name__ == "__main__":
    unittest.main()
