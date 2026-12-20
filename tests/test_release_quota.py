"""Server-side Single Song release quota (submissions.limits)."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app.modules.auth.dependencies import CurrentUser
from app.modules.billing.plans import Plan
from app.modules.billing import service as billing_service
from app.modules.submissions import limits
from tests.fakes import FakeClient, FakeQuery

USER = CurrentUser(id="u1", email="Artist@Example.com", role="authenticated", plan=Plan.SINGLE_SONG)


def _client(sub_row, submissions):
    return FakeClient({
        "subscriptions": FakeQuery(data=[sub_row] if sub_row else []),
        "submissions": FakeQuery(data=submissions),
    })


class AssertReleaseQuotaTests(unittest.TestCase):
    def _run(self, sub_row, submissions):
        client = _client(sub_row, submissions)
        with patch.object(limits, "get_service_client", return_value=client), \
             patch.object(limits, "load_subscription_strict", return_value=sub_row):
            limits.assert_release_quota(USER)

    def test_single_song_with_no_releases_passes(self):
        self._run({"plan": "single-song", "status": "active", "started_at": "2026-01-01T00:00:00+00:00"}, [])

    def test_single_song_with_one_release_is_blocked(self):
        with self.assertRaises(HTTPException) as ctx:
            self._run({"plan": "single-song", "status": "active", "started_at": "2026-01-01T00:00:00+00:00"},
                      [{"id": "s1"}])
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.detail["error"], "release_quota_exceeded")
        self.assertEqual(ctx.exception.detail["used"], 1)

    def test_consumed_plan_stays_blocked_after_status_flips_to_expired(self):
        # mark_consumed() sets status='expired' -> effective plan is Free, but the
        # raw row is still single-song, so the lock must still apply.
        with self.assertRaises(HTTPException) as ctx:
            self._run({"plan": "single-song", "status": "expired", "started_at": "2026-01-01T00:00:00+00:00"},
                      [{"id": "s1"}])
        self.assertEqual(ctx.exception.status_code, 403)

    def test_unlimited_plans_never_blocked(self):
        for plan in ("starter", "single-artist", "double-artist", "label"):
            self._run({"plan": plan, "status": "active", "started_at": "2026-01-01T00:00:00+00:00",
                       "expires_at": "2099-01-01T00:00:00+00:00"},
                      [{"id": f"s{i}"} for i in range(50)])

    def test_free_plan_is_capped_at_ten(self):
        free = {"plan": "free", "status": "active", "started_at": "2026-01-01T00:00:00+00:00"}
        self._run(free, [{"id": f"s{i}"} for i in range(9)])  # 9 used -> still allowed
        with self.assertRaises(HTTPException) as ctx:
            self._run(free, [{"id": f"s{i}"} for i in range(10)])
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.detail["plan"], "free")
        self.assertEqual(ctx.exception.detail["max_releases"], 10)

    def test_free_counts_lifetime_not_since_started_at(self):
        # Re-choosing Free resets started_at; the cap must not reset with it.
        seen = {}

        def spy(email, since):
            seen["since"] = since
            return 10

        row = {"plan": "free", "status": "active", "started_at": "2026-12-20T00:00:00+00:00"}
        with patch.object(limits, "releases_used_since", side_effect=spy):
            self.assertTrue(limits.quota_state("u1", "a@b.com", row)["locked"])
        self.assertIsNone(seen["since"])

    def test_lapsed_paid_plan_is_held_to_the_free_cap(self):
        lapsed = {"plan": "starter", "status": "active", "started_at": "2025-01-01T00:00:00+00:00",
                  "expires_at": "2025-06-01T00:00:00+00:00"}
        with self.assertRaises(HTTPException):
            self._run(lapsed, [{"id": f"s{i}"} for i in range(10)])

    def test_single_song_to_free_cannot_reset_the_allowance(self):
        # Used the one paid release, then re-chose Free (fresh started_at, plan now 'free').
        free_again = {"plan": "free", "status": "active", "started_at": "2026-12-20T00:00:00+00:00"}
        self._run(free_again, [{"id": "paid-one"}])  # 1 of 10 used: allowed, but it counts

    def test_missing_subscription_row_is_treated_as_free(self):
        self._run(None, [{"id": "s1"}])
        with self.assertRaises(HTTPException):
            self._run(None, [{"id": f"s{i}"} for i in range(10)])

    def test_subscription_read_error_fails_closed_with_503(self):
        # The old get_subscription() swallowed this and returned None -> fail OPEN.
        with patch.object(limits, "load_subscription_strict", side_effect=RuntimeError("supabase down")):
            with self.assertRaises(HTTPException) as ctx:
                limits.assert_release_quota(USER)
        self.assertEqual(ctx.exception.status_code, 503)

    def test_count_error_fails_closed_with_503(self):
        row = {"plan": "single-song", "status": "active", "started_at": "2026-01-01T00:00:00+00:00"}
        with patch.object(limits, "load_subscription_strict", return_value=row), \
             patch.object(limits, "releases_used_since", side_effect=RuntimeError("db down")):
            with self.assertRaises(HTTPException) as ctx:
                limits.assert_release_quota(USER)
        self.assertEqual(ctx.exception.status_code, 503)


class QuotaStateTests(unittest.TestCase):
    def test_remaining_and_locked(self):
        row = {"plan": "single-song", "started_at": "2026-01-01T00:00:00+00:00"}
        with patch.object(limits, "releases_used_since", return_value=0):
            s = limits.quota_state("u1", "a@b.com", row)
        self.assertEqual((s["limited"], s["remaining"], s["locked"]), (True, 1, False))
        with patch.object(limits, "releases_used_since", return_value=1):
            s = limits.quota_state("u1", "a@b.com", row)
        self.assertEqual((s["remaining"], s["locked"]), (0, True))

    def test_uncapped_plan(self):
        s = limits.quota_state("u1", "a@b.com", {"plan": "label", "status": "active"})
        self.assertFalse(s["limited"])
        self.assertFalse(s["locked"])


class SubscriptionLifecycleWritesTests(unittest.TestCase):
    def test_mark_consumed_sets_expired(self):
        q = FakeQuery(data=[{"user_id": "u1", "status": "active"}])
        client = FakeClient({"subscriptions": q})
        with patch.object(billing_service, "get_service_client", return_value=client):
            billing_service.mark_consumed("u1")
        self.assertEqual(q.last_update, {"status": "expired"})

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


class BillingMeQuotaFieldsTests(unittest.TestCase):
    """/billing/me is what the banner and PlanGate read to lock a consumed Single Song."""

    def _me(self, row, used):
        from fastapi.testclient import TestClient

        from app.main import app
        from app.modules.auth.dependencies import get_current_user
        from app.modules.billing import router as billing_router

        app.dependency_overrides[get_current_user] = lambda: USER
        try:
            with patch.object(billing_router, "get_subscription", return_value=row), \
                 patch.object(limits, "releases_used_since", return_value=used):
                return TestClient(app).get("/billing/me").json()
        finally:
            app.dependency_overrides.pop(get_current_user, None)

    def test_consumed_single_song_reports_locked_even_though_effective_plan_is_free(self):
        body = self._me({"plan": "single-song", "status": "expired", "started_at": "2026-01-01T00:00:00+00:00",
                         "plan_confirmed": True}, used=1)
        self.assertEqual(body["plan"], "free")
        self.assertTrue(body["release_locked"])
        self.assertEqual((body["releases_used"], body["releases_remaining"]), (1, 0))

    def test_fresh_single_song_has_one_release_left(self):
        body = self._me({"plan": "single-song", "status": "active", "started_at": "2026-01-01T00:00:00+00:00",
                         "expires_at": "2099-01-01T00:00:00+00:00", "plan_confirmed": True}, used=0)
        self.assertEqual(body["plan"], "single-song")
        self.assertFalse(body["release_locked"])
        self.assertEqual(body["releases_remaining"], 1)

    def test_uncapped_plan_has_no_remaining_limit(self):
        body = self._me({"plan": "starter", "status": "active", "started_at": "2026-01-01T00:00:00+00:00",
                         "expires_at": "2099-01-01T00:00:00+00:00", "plan_confirmed": True}, used=7)
        self.assertFalse(body["release_locked"])
        self.assertIsNone(body["releases_remaining"])


if __name__ == "__main__":
    unittest.main()
