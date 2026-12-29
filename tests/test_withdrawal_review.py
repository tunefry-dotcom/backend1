"""PATCH /admin/withdrawals/{id} — paid amounts must stay counted as withdrawn.

Regression for the 2026-12 double-payout incident: marking a request paid
never added it to artist_balances.total_withdrawn, so the next
recompute_balance() resurrected the paid amount into available_balance and
the artist withdrew it again.
"""

from __future__ import annotations

import asyncio
import unittest
from decimal import Decimal
from unittest.mock import patch

from fastapi import HTTPException

from app.modules.admin import router as admin_router
from app.modules.earnings import service as earnings_service
from tests.fakes import FakeClient, FakeQuery

EMAIL = "artist@example.com"


class StatusFilteringQuery(FakeQuery):
    """FakeQuery that honours .eq("status", X) — the base fake ignores every
    filter, which would make recompute_balance's pending-only sum count a
    just-paid row as still pending."""

    def eq(self, col, val, *a, **k):
        if col == "status":
            self._status_filter = val
        return self

    def update(self, row, *a, **k):
        # Apply to matching rows only (the conditional .eq("status","pending")
        # comes after .update() in the chain, so resolve at execute time).
        self._pending_update = row
        self.last_update = row
        return self

    def execute(self):
        flt = getattr(self, "_status_filter", None)
        self._status_filter = None
        upd = getattr(self, "_pending_update", None)
        self._pending_update = None
        rows = [r for r in self._data if flt is None or r.get("status") == flt]
        if upd is not None:
            for r in rows:
                r.update(upd)
        return type(super().execute())(rows)


def _client(status: str = "pending", amount: str = "4000",
            earned: str = "10000", withdrawn: str = "2000"):
    return FakeClient({
        "withdrawal_requests": StatusFilteringQuery([
            {"id": "w1", "user_email": EMAIL, "amount": amount, "status": status},
        ]),
        "artist_balances": FakeQuery([{
            "user_email": EMAIL, "total_earned": earned,
            "total_withdrawn": withdrawn, "available_balance": "0",
        }]),
        "song_stats": FakeQuery([{"revenue": earned}]),
        "referral_earnings": FakeQuery([]),
        "balance_adjustments": FakeQuery([]),
    })


def _review(client, status: str):
    body = admin_router.WithdrawalReviewBody(status=status, admin_note="note")
    with patch.object(admin_router, "get_service_client", return_value=client), \
         patch.object(earnings_service, "get_service_client", return_value=client):
        return asyncio.run(admin_router.review_withdrawal("w1", body))


class ReviewWithdrawalTests(unittest.TestCase):
    def test_paid_adds_to_total_withdrawn_and_is_not_resurrected(self):
        client = _client()
        res = _review(client, "paid")
        self.assertEqual(res["balance"]["total_withdrawn"], 6000.0)
        # 10000 earned − (2000 legacy + 4000 paid) = 4000, NOT 8000.
        self.assertEqual(res["balance"]["available_balance"], 4000.0)

        with patch.object(earnings_service, "get_service_client", return_value=client):
            again = earnings_service.recompute_balance(EMAIL)
        self.assertEqual(again["available_balance"], 4000.0)
        self.assertEqual(Decimal(str(again["total_withdrawn"])), Decimal("6000"))

    def test_declined_releases_amount_and_leaves_total_withdrawn(self):
        res = _review(_client(), "declined")
        self.assertEqual(res["balance"]["total_withdrawn"], 2000.0)
        self.assertEqual(res["balance"]["available_balance"], 8000.0)

    def test_already_processed_request_is_rejected(self):
        for prior in ("paid", "declined"):
            client = _client(status=prior)
            with self.assertRaises(HTTPException) as ctx:
                _review(client, "paid")
            self.assertEqual(ctx.exception.status_code, 409)
            bal = client.table("artist_balances")
            self.assertFalse(hasattr(bal, "last_update"), f"balance touched for {prior}")


def _baseline_client(status: str, baseline="2000", stored="2000"):
    client = _client(status=status, withdrawn=stored)
    client.table("artist_balances")._data[0]["withdrawn_baseline"] = baseline
    return client


class WithdrawnBaselineTests(unittest.TestCase):
    """Migration 0022: withdrawn = baseline + paid requests, whatever is stored."""

    def _recompute(self, client):
        with patch.object(earnings_service, "get_service_client", return_value=client):
            return earnings_service.recompute_balance(EMAIL)

    def test_paid_request_missed_by_the_stored_total_still_counts(self):
        client = _baseline_client("paid", stored="2000")  # the 2026-12-16 state
        for _ in range(2):
            self.assertEqual(self._recompute(client),
                             {"total_earned": 10000.0, "total_withdrawn": 6000.0, "available_balance": 4000.0})

    def test_marking_paid_counts_once(self):
        res = _review(_baseline_client("pending"), "paid")
        self.assertEqual(res["balance"]["total_withdrawn"], 6000.0)
        self.assertEqual(res["balance"]["available_balance"], 4000.0)

    def test_null_baseline_keeps_the_stored_total(self):
        self.assertEqual(self._recompute(_baseline_client("paid", None, "3537.92"))["total_withdrawn"], 3537.92)

    def test_deleting_a_paid_request_does_not_return_the_money(self):
        client = _baseline_client("paid")
        with patch.object(admin_router, "get_service_client", return_value=client), \
             patch.object(earnings_service, "get_service_client", return_value=client):
            asyncio.run(admin_router.delete_withdrawal("w1"))
        client.table("withdrawal_requests")._data = []
        self.assertEqual(self._recompute(client)["available_balance"], 4000.0)

    def test_failed_ledger_read_leaves_the_saved_balance_alone(self):
        client = _baseline_client("paid")
        with patch.object(client.table("balance_adjustments"), "execute", side_effect=RuntimeError("timeout")):
            with self.assertRaises(RuntimeError):
                self._recompute(client)
        self.assertFalse(hasattr(client.table("artist_balances"), "last_upsert"))


if __name__ == "__main__":
    unittest.main()
