"""Razorpay amount, verify-payment amount check and the /billing/plans catalogue
against live pricing (billing/pricing.py): DB list price + any in-window offer."""

from __future__ import annotations

import hashlib
import hmac
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from app.modules.billing import payment, pricing
from app.modules.billing.plans import Plan
from app.modules.billing import router as billing_router

NOW = datetime.now(timezone.utc)


def _offer(prices, *, enabled=True, start=-1, end=1, label="Christmas Offer"):
    return {
        "id": "o1", "name": "Christmas", "label": label, "enabled": enabled,
        "starts_at": (NOW + timedelta(days=start)).isoformat(),
        "ends_at": (NOW + timedelta(days=end)).isoformat(),
        "prices": prices,
    }


def _rows(plan_rows=None, offers=None):
    return mock.patch.object(pricing, "_rows", return_value=(plan_rows or [], offers or []))


class DefaultPriceTests(unittest.TestCase):
    """No DB rows (or table missing): built-in list prices, no offer."""

    def test_list_prices_charged(self):
        with _rows(), mock.patch.object(payment.settings, "payment_amount_divisor", 1):
            self.assertEqual(payment.amount_paise(Plan.LABEL), 699900)
            self.assertEqual(payment.amount_paise(Plan.DOUBLE_ARTIST), 299900)
            for plan in Plan:
                self.assertEqual(pricing.offer_pct(plan), 0)

    def test_free_is_always_zero(self):
        with _rows([{"plan": "free", "price_inr": 500}]):
            self.assertEqual(pricing.list_price_inr(Plan.FREE), 0)


class AdminListPriceTests(unittest.TestCase):
    def test_admin_edited_price_is_charged(self):
        with _rows([{"plan": "label", "price_inr": 7499}]), \
             mock.patch.object(payment.settings, "payment_amount_divisor", 1):
            self.assertEqual(pricing.list_price_inr(Plan.LABEL), 7499)
            self.assertEqual(payment.amount_paise(Plan.LABEL), 749900)


class LiveOfferTests(unittest.TestCase):
    OFFER = {"label": 6299, "double-artist": 2699}

    def test_offer_price_charged_and_displayed_consistently(self):
        with _rows(offers=[_offer(self.OFFER)]), \
             mock.patch.object(payment.settings, "payment_amount_divisor", 1):
            self.assertEqual(pricing.offer_price_inr(Plan.LABEL), 6299)
            self.assertEqual(payment.amount_paise(Plan.LABEL), 629900)
            self.assertEqual(pricing.list_price_inr(Plan.LABEL), 6999)
            self.assertEqual(pricing.offer_pct(Plan.LABEL), 10)
            self.assertEqual(pricing.offer_label(Plan.LABEL), "Christmas Offer")
            # a plan the event does not list is untouched
            self.assertEqual(pricing.offer_price_inr(Plan.STARTER), 999)
            self.assertIsNone(pricing.offer_label(Plan.STARTER))

    def test_catalogue_endpoint_matches_charge(self):
        with _rows(offers=[_offer(self.OFFER)]):
            by_id = {s.id: s for s in
                     [billing_router._plan_summary(p) for p in Plan]}
            lab = by_id[Plan.LABEL]
            self.assertEqual((lab.price_inr, lab.offer_price_inr, lab.offer_pct), (6999, 6299, 10))
            self.assertIsNotNone(lab.offer_ends_at)
            self.assertIsNone(by_id[Plan.STARTER].offer_ends_at)

    def test_future_expired_and_disabled_offers_do_not_apply(self):
        for offer in (_offer(self.OFFER, start=1, end=2),
                      _offer(self.OFFER, start=-3, end=-1),
                      _offer(self.OFFER, enabled=False)):
            with _rows(offers=[offer]):
                self.assertEqual(pricing.offer_price_inr(Plan.LABEL), 6999)

    def test_offer_not_below_list_is_ignored(self):
        with _rows(offers=[_offer({"label": 6999})]):
            self.assertEqual(pricing.offer_price_inr(Plan.LABEL), 6999)
            self.assertEqual(pricing.offer_pct(Plan.LABEL), 0)

    def test_divisor_still_applies(self):
        with _rows(offers=[_offer({"single-artist": 1439})]), \
             mock.patch.object(payment.settings, "payment_amount_divisor", 100):
            self.assertEqual(payment.amount_paise(Plan.SINGLE_ARTIST), 1439)


class VerifyAmountTests(unittest.TestCase):
    SECRET = "secret"

    def _verify(self, order_amount: int):
        order_id, pay_id = "order_1", "pay_1"
        sig = hmac.new(self.SECRET.encode(), f"{order_id}|{pay_id}".encode(), hashlib.sha256).hexdigest()
        resp = mock.Mock()
        resp.json.return_value = {
            "status": "paid", "amount": order_amount,
            "notes": {"user_id": "u1", "plan": Plan.SINGLE_ARTIST.value},
        }
        with mock.patch.object(payment, "_check_enabled", return_value=("key", self.SECRET)), \
             mock.patch.object(payment.settings, "payment_amount_divisor", 1), \
             mock.patch.object(payment.httpx, "get", return_value=resp):
            payment.verify_payment("u1", Plan.SINGLE_ARTIST, order_id, pay_id, sig)

    def test_accepts_discounted_amount_during_offer(self):
        with _rows(offers=[_offer({"single-artist": 1439})]):
            self._verify(143900)

    def test_rejects_list_price_order_during_offer(self):
        with _rows(offers=[_offer({"single-artist": 1439})]), self.assertRaises(payment.PaymentError):
            self._verify(159900)

    def test_rejects_discounted_order_once_offer_is_over(self):
        with _rows(), self.assertRaises(payment.PaymentError):
            self._verify(143900)


if __name__ == "__main__":
    unittest.main()
