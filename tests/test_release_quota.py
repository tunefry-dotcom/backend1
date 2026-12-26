"""Free plan is capped at 10 releases (owner's decision, 2026-12-27).

Offline: the DB is faked in both the limits module and the billing lookup.
"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.main import app
from app.modules.auth.dependencies import CurrentUser, get_current_user
from app.modules.billing import router as billing_router
from app.modules.billing.plans import Plan
from app.modules.submissions import limits
from app.modules.submissions import router as sub_router
from tests.fakes import FakeClient, FakeQuery

PAST = "2020-01-01T00:00:00+00:00"
FUTURE = "2099-01-01T00:00:00+00:00"


def _user(plan: Plan = Plan.FREE) -> CurrentUser:
    return CurrentUser(id="u1", email="Artist@Example.com", role="authenticated", plan=plan)


def _client(sub_row, releases: int) -> FakeClient:
    return FakeClient({
        "subscriptions": FakeQuery(data=[sub_row] if sub_row else []),
        "submissions": FakeQuery(data=[{"id": str(i)} for i in range(releases)]),
    })


class QuotaTests(unittest.TestCase):
    def _check(self, sub_row, releases: int):
        with patch.object(limits, "get_service_client", return_value=_client(sub_row, releases)):
            limits.assert_release_quota(_user())

    def _assert_blocked(self, sub_row, releases: int):
        with self.assertRaises(HTTPException) as ctx:
            self._check(sub_row, releases)
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.detail, {
            "error": "release_quota_exceeded", "plan": "free", "max_releases": 10, "used": releases,
        })

    def test_free_with_nine_releases_may_upload(self):
        self._check({"plan": "free", "status": "active"}, 9)

    def test_free_with_ten_releases_is_blocked(self):
        self._assert_blocked({"plan": "free", "status": "active"}, 10)

    def test_no_subscription_row_counts_as_free(self):
        self._assert_blocked(None, 10)

    def test_expired_paid_plan_and_used_single_song_are_held_to_the_cap(self):
        self._assert_blocked({"plan": "starter", "status": "active", "expires_at": PAST}, 12)
        self._assert_blocked({"plan": "single-song", "status": "expired", "expires_at": FUTURE}, 12)

    def test_paid_plans_are_never_counted(self):
        for plan in ("single-song", "starter", "single-artist", "double-artist", "label"):
            row = {"plan": plan, "status": "active", "expires_at": FUTURE}
            with patch.object(limits, "free_releases_used") as count:
                self._check(row, 500)
                count.assert_not_called()

    def test_database_error_fails_closed_with_503(self):
        with patch.object(limits, "load_subscription_strict", side_effect=RuntimeError("down")):
            with self.assertRaises(HTTPException) as ctx:
                limits.assert_release_quota(_user())
        self.assertEqual(ctx.exception.status_code, 503)


class EndpointTests(unittest.TestCase):
    def setUp(self):
        app.dependency_overrides[get_current_user] = lambda: _user()
        self.client = TestClient(app)

    def tearDown(self):
        app.dependency_overrides.pop(get_current_user, None)

    def test_refused_upload_touches_neither_r2_nor_the_database_insert(self):
        with patch.object(limits, "get_service_client", return_value=_client(None, 10)), \
             patch.object(sub_router, "upload_fileobj") as upload, \
             patch.object(sub_router, "_save") as save:
            for path in ("/submissions/song", "/submissions/album"):
                resp = self.client.post(
                    path, data={"song_title": "X"}, files={"cover_art": ("a.jpg", b"x", "image/jpeg")},
                )
                self.assertEqual(resp.status_code, 403)
                self.assertEqual(resp.json()["detail"]["error"], "release_quota_exceeded")
        upload.assert_not_called()
        save.assert_not_called()

    def _me(self, sub_row, releases: int) -> dict:
        with patch.object(billing_router, "get_subscription", return_value=sub_row), \
             patch.object(limits, "get_service_client", return_value=_client(sub_row, releases)):
            return self.client.get("/billing/me").json()

    def test_billing_me_reports_the_free_counter(self):
        body = self._me({"plan": "free", "status": "active"}, 3)
        self.assertEqual(
            (body["releases_used"], body["releases_remaining"], body["release_locked"]), (3, 7, False),
        )
        self.assertTrue(self._me({"plan": "free", "status": "active"}, 11)["release_locked"])

    def test_billing_me_has_no_counter_on_paid_plans(self):
        body = self._me({"plan": "starter", "status": "active", "expires_at": FUTURE}, 40)
        self.assertEqual((body["releases_remaining"], body["release_locked"]), (None, False))


if __name__ == "__main__":
    unittest.main()
