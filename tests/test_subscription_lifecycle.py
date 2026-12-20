"""Plan lifecycle: 1-year paid term, expiry resolving to Free, consumed Single Song."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app.modules.billing import service as billing_service
from app.modules.billing.plans import Plan
from tests.fakes import FakeClient, FakeQuery


def _iso(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


class PlanTermTests(unittest.TestCase):
    def _assign(self, plan):
        q = FakeQuery(data=[])
        client = FakeClient({"subscriptions": q})
        with patch.object(billing_service, "get_service_client", return_value=client):
            billing_service.assign_plan("u1", plan)
        return q.last_upsert

    def test_paid_plans_last_one_year(self):
        for plan in (Plan.SINGLE_SONG, Plan.STARTER, Plan.SINGLE_ARTIST, Plan.DOUBLE_ARTIST, Plan.LABEL):
            rec = self._assign(plan)
            days = (billing_service._parse_ts(rec["expires_at"]) - datetime.now(timezone.utc)).days
            self.assertIn(days, (364, 365), plan)

    def test_free_never_expires(self):
        self.assertIsNone(self._assign(Plan.FREE)["expires_at"])


class EffectivePlanTests(unittest.TestCase):
    def test_paid_plan_is_live_within_its_year(self):
        row = {"plan": "single-artist", "status": "active", "expires_at": _iso(100)}
        self.assertIs(billing_service.effective_plan(row), Plan.SINGLE_ARTIST)

    def test_paid_plan_past_its_year_is_free(self):
        row = {"plan": "single-artist", "status": "active", "expires_at": _iso(-1)}
        self.assertIs(billing_service.effective_plan(row), Plan.FREE)

    def test_consumed_single_song_is_free(self):
        row = {"plan": "single-song", "status": "expired", "expires_at": _iso(300)}
        self.assertIs(billing_service.effective_plan(row), Plan.FREE)

    def test_cancelled_is_free(self):
        row = {"plan": "label", "status": "cancelled", "expires_at": _iso(300)}
        self.assertIs(billing_service.effective_plan(row), Plan.FREE)


class LifecycleWritesTests(unittest.TestCase):
    def test_mark_consumed_sets_expired(self):
        q = FakeQuery(data=[{"user_id": "u1", "status": "active"}])
        client = FakeClient({"subscriptions": q})
        with patch.object(billing_service, "get_service_client", return_value=client):
            billing_service.mark_consumed("u1")
        self.assertEqual(q.last_update, {"status": "expired"})

    def test_mark_consumed_never_raises(self):
        with patch.object(billing_service, "get_service_client", side_effect=RuntimeError("db down")):
            billing_service.mark_consumed("u1")  # best effort: the submission is already saved

    def test_expire_due_subscriptions_returns_count(self):
        q = FakeQuery(data=[{"user_id": "a"}, {"user_id": "b"}])
        client = FakeClient({"subscriptions": q})
        with patch.object(billing_service, "get_service_client", return_value=client):
            self.assertEqual(billing_service.expire_due_subscriptions(), 2)
        self.assertEqual(q.last_update, {"status": "expired"})

    def test_expire_due_subscriptions_none_due(self):
        client = FakeClient({"subscriptions": FakeQuery(data=[])})
        with patch.object(billing_service, "get_service_client", return_value=client):
            self.assertEqual(billing_service.expire_due_subscriptions(), 0)


if __name__ == "__main__":
    unittest.main()
