"""Admin endpoints: effective plan in the user list, and the email-change flow."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.modules.admin import email_migration
from app.modules.admin import router as admin_router

H = {"X-Admin-Secret": "test-admin-secret"}


def _iso(delta_days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=delta_days)).isoformat()


class _AdminBase(unittest.TestCase):
    def setUp(self):
        self._prev = settings.admin_secret
        settings.admin_secret = "test-admin-secret"
        self.client = TestClient(app)

    def tearDown(self):
        settings.admin_secret = self._prev


class UserListEffectivePlanTests(_AdminBase):
    def _list(self, subs):
        users = [SimpleNamespace(id=s["user_id"], email=f"{s['user_id']}@x.com", app_metadata={},
                                 user_metadata={}, created_at=None, last_sign_in_at=None) for s in subs]

        def rows(_svc, table, *_a, **_k):
            return subs if table == "subscriptions" else []

        with patch.object(admin_router, "get_service_client", return_value=MagicMock()), \
             patch.object(admin_router, "_fetch_all_users", return_value=users), \
             patch.object(admin_router, "_fetch_all_rows", side_effect=rows):
            resp = self.client.get("/admin/users", headers=H)
        self.assertEqual(resp.status_code, 200)
        return {u["id"]: u for u in resp.json()["users"]}

    def test_expired_paid_plan_loses_its_tag_even_though_row_still_says_active(self):
        out = self._list([
            {"user_id": "lapsed", "plan": "single-artist", "status": "active", "expires_at": _iso(-3)},
            {"user_id": "live", "plan": "single-artist", "status": "active", "expires_at": _iso(200)},
            {"user_id": "free", "plan": "free", "status": "active", "expires_at": None},
            {"user_id": "gone", "plan": "label", "status": "cancelled", "expires_at": _iso(200)},
        ])
        lapsed = out["lapsed"]
        self.assertEqual(lapsed["plan"], "free")
        self.assertEqual(lapsed["plan_name"], "Free")
        self.assertEqual(lapsed["status"], "expired")
        self.assertEqual(lapsed["purchased_plan"], "single-artist")
        self.assertEqual(lapsed["purchased_plan_name"], "Single Artist")

        self.assertEqual(out["live"]["plan"], "single-artist")
        self.assertIsNone(out["live"]["purchased_plan"])
        self.assertEqual(out["free"]["plan"], "free")
        self.assertIsNone(out["free"]["purchased_plan"])
        self.assertEqual(out["gone"]["plan"], "free")
        self.assertEqual(out["gone"]["purchased_plan"], "label")


class ChangeEmailEndpointTests(_AdminBase):
    def _svc(self, current="old@x.com", update_error=None):
        svc = MagicMock()
        svc.auth.admin.get_user_by_id.return_value = SimpleNamespace(user=SimpleNamespace(email=current))
        if update_error:
            svc.auth.admin.update_user_by_id.side_effect = update_error
        return svc

    def test_success_updates_login_moves_data_and_recomputes_wallet(self):
        svc = self._svc()
        with patch.object(admin_router, "get_service_client", return_value=svc), \
             patch.object(email_migration, "rename_user_email", return_value={"submissions": 3}) as ren, \
             patch.object(admin_router, "recompute_balance") as rb:
            resp = self.client.patch("/admin/users/u1/email", json={"new_email": " New@X.com "}, headers=H)
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual((body["old_email"], body["new_email"], body["moved"]), ("old@x.com", "new@x.com", {"submissions": 3}))
        svc.auth.admin.update_user_by_id.assert_called_once_with("u1", {"email": "new@x.com", "email_confirm": True})
        ren.assert_called_once_with("old@x.com", "new@x.com")
        rb.assert_called_once_with("new@x.com")

    def test_address_already_in_use_is_409_and_no_data_is_touched(self):
        svc = self._svc(update_error=Exception("A user with this email address has already been registered"))
        with patch.object(admin_router, "get_service_client", return_value=svc), \
             patch.object(email_migration, "rename_user_email") as ren:
            resp = self.client.patch("/admin/users/u1/email", json={"new_email": "taken@x.com"}, headers=H)
        self.assertEqual(resp.status_code, 409)
        ren.assert_not_called()

    def test_data_failure_rolls_back_and_reverts_login_email(self):
        svc = self._svc()
        err = email_migration.RenameError("Failed while updating song_stats: boom", table="song_stats", rolled_back=True)
        with patch.object(admin_router, "get_service_client", return_value=svc), \
             patch.object(email_migration, "rename_user_email", side_effect=err):
            resp = self.client.patch("/admin/users/u1/email", json={"new_email": "new@x.com"}, headers=H)
        self.assertEqual(resp.status_code, 502)
        self.assertIn("rolled back", resp.json()["detail"])
        calls = [c.args for c in svc.auth.admin.update_user_by_id.call_args_list]
        self.assertEqual(calls[-1], ("u1", {"email": "old@x.com", "email_confirm": True}))

    def test_unrecoverable_failure_says_partial_state(self):
        svc = self._svc()
        err = email_migration.RenameError("Failed while updating song_stats: boom", table="song_stats", rolled_back=False)
        with patch.object(admin_router, "get_service_client", return_value=svc), \
             patch.object(email_migration, "rename_user_email", side_effect=err):
            resp = self.client.patch("/admin/users/u1/email", json={"new_email": "new@x.com"}, headers=H)
        self.assertEqual(resp.status_code, 502)
        self.assertIn("PARTIAL STATE", resp.json()["detail"])

    def test_validation(self):
        svc = self._svc()
        with patch.object(admin_router, "get_service_client", return_value=svc):
            for bad in ("not-an-email", "a@b", "OLD@x.com", ""):
                r = self.client.patch("/admin/users/u1/email", json={"new_email": bad}, headers=H)
                self.assertEqual(r.status_code, 400, bad)
        svc.auth.admin.update_user_by_id.assert_not_called()

    def test_requires_admin_secret(self):
        r = self.client.patch("/admin/users/u1/email", json={"new_email": "n@x.com"})
        self.assertEqual(r.status_code, 403)

    def test_preview_reports_counts_and_conflicts(self):
        svc = self._svc()
        with patch.object(admin_router, "get_service_client", return_value=svc), \
             patch.object(email_migration, "preview", return_value={"submissions": 14, "song_stats": 203, "_conflicts": 1}):
            r = self.client.get("/admin/users/u1/email-change-preview", params={"new_email": "n@x.com"}, headers=H)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["affected"], {"submissions": 14, "song_stats": 203})
        self.assertEqual(r.json()["conflicts"], 1)


class UpdateUserPlanTests(_AdminBase):
    """Saving a profile edit must not silently renew / re-grant the plan."""

    def _patch(self, prev_row, plan):
        svc = MagicMock()
        svc.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value = \
            SimpleNamespace(data=[prev_row] if prev_row else [])
        with patch.object(admin_router, "get_service_client", return_value=svc), \
             patch.object(admin_router, "assign_plan") as assign, \
             patch.object(admin_router, "credit_referral") as credit, \
             patch.object(admin_router.profile_service, "upsert_profile"):
            resp = self.client.patch("/admin/users/u1", json={"plan": plan, "full_name": "New Name"}, headers=H)
        self.assertEqual(resp.status_code, 200, resp.text)
        return assign, credit

    def test_same_live_plan_is_a_noop(self):
        assign, credit = self._patch(
            {"plan": "single-artist", "status": "active", "expires_at": _iso(100)}, "single-artist")
        assign.assert_not_called()
        credit.assert_not_called()

    def test_reselecting_a_consumed_plan_is_a_deliberate_renewal(self):
        # status flipped to expired by the quota: the row is not live, so choosing it again
        # (a fresh Single Song credit) must go through assign_plan. The no-op case above is
        # what protects an ordinary profile save from doing this by accident.
        assign, _ = self._patch({"plan": "single-song", "status": "expired", "expires_at": _iso(300)}, "single-song")
        assign.assert_called_once()  # deliberate re-selection of a lapsed plan == renewal

    def test_lapsed_plan_reselected_is_a_renewal_without_double_referral(self):
        assign, credit = self._patch(
            {"plan": "single-artist", "status": "active", "expires_at": _iso(-2)}, "single-artist")
        assign.assert_called_once()
        credit.assert_not_called()

    def test_real_change_assigns_and_credits_referral(self):
        assign, credit = self._patch({"plan": "free", "status": "active", "expires_at": None}, "label")
        assign.assert_called_once()
        credit.assert_called_once()


class ReferralSettingsAdminTests(_AdminBase):
    def test_put_validates_and_saves(self):
        with patch.object(admin_router.referral_settings, "set_commission_pct") as setp:
            from decimal import Decimal

            setp.return_value = Decimal("15.00")
            ok = self.client.put("/admin/referral-settings", json={"commission_pct": 15}, headers=H)
            setp.side_effect = ValueError("Commission must be between 0 and 100.")
            bad = self.client.put("/admin/referral-settings", json={"commission_pct": 500}, headers=H)
        self.assertEqual(ok.json(), {"commission_pct": 15.0})
        self.assertEqual(bad.status_code, 422)

    def test_requires_admin_secret(self):
        self.assertEqual(self.client.put("/admin/referral-settings", json={"commission_pct": 5}).status_code, 403)
        self.assertEqual(self.client.get("/admin/referral-settings").status_code, 403)


if __name__ == "__main__":
    unittest.main()
