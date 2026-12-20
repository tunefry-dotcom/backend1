"""Cascading email rename (admin.email_migration)."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from app.modules.admin import email_migration as em
from tests.fakes import FakeClient, FakeQuery


def _client(**rows):
    """FakeClient with every email-keyed table present (empty unless given)."""
    tables = {t: FakeQuery(data=rows.get(t, [])) for t, _ in (*em.SIMPLE_TABLES, *em.KEYED_TABLES)}
    return FakeClient(tables)


class RenameTests(unittest.TestCase):
    def _run(self, client, old="Old@X.com", new="New@X.com"):
        with patch.object(em, "get_service_client", return_value=client):
            return em.rename_user_email(old, new)

    def test_every_simple_table_is_rewritten_and_counted(self):
        client = _client(
            submissions=[{"id": 1}, {"id": 2}],
            song_stats=[{"id": 1}],
            referral_earnings=[{"id": 1}],
            blog_posts=[{"id": 1}],
            notifications=[{"id": 1}],
        )
        moved = self._run(client)
        self.assertEqual(moved["submissions"], 2)
        self.assertEqual(moved["song_stats"], 1)
        for t in ("referral_earnings", "blog_posts", "notifications"):
            self.assertEqual(moved[t], 1, t)
        self.assertEqual(client.table("submissions").last_update, {"user_email": "new@x.com"})
        # The referrer column is the one that differs from user_email.
        self.assertEqual(client.table("referral_earnings").last_update, {"referrer_email": "new@x.com"})
        self.assertEqual(client.table("blog_posts").last_update, {"author_email": "new@x.com"})
        self.assertEqual(client.table("notifications").last_update, {"recipient_email": "new@x.com"})

    def test_empty_tables_are_not_written(self):
        client = _client(submissions=[{"id": 1}])
        moved = self._run(client)
        self.assertEqual(moved, {"submissions": 1})
        self.assertFalse(hasattr(client.table("song_stats"), "last_update"))

    def test_wallet_row_is_moved_not_rebuilt(self):
        client = _client(artist_balances=[{"user_email": "old@x.com", "total_withdrawn": "500"}])
        # No row under the new email -> second lookup must be empty, first returns the row.
        calls = {"n": 0}
        q = client.table("artist_balances")
        real_execute = q.execute

        def execute():
            calls["n"] += 1
            if calls["n"] == 2:  # the lookup of the NEW address
                q._data_backup, q._data = q._data, []
                r = real_execute()
                q._data = q._data_backup
                return r
            return real_execute()

        q.execute = execute
        moved = self._run(client)
        self.assertEqual(moved.get("artist_balances"), 1)
        self.assertEqual(q.last_update, {"user_email": "new@x.com"})

    def test_wallet_collision_merges_total_withdrawn_and_deletes_old(self):
        client = _client(artist_balances=[{"user_email": "x", "total_withdrawn": "300"}])
        moved = self._run(client)  # both lookups return the same fake row -> merge path
        self.assertEqual(moved.get("artist_balances"), 1)
        self.assertEqual(client.table("artist_balances").last_update, {"total_withdrawn": "600"})
        self.assertTrue(client.table("artist_balances").deleted)

    def test_blog_credits_collision_sums_credits(self):
        client = _client(blog_publish_credits=[{"free_article_used": False, "credits_remaining": 3}])
        self._run(client)
        self.assertEqual(
            client.table("blog_publish_credits").last_update,
            {"free_article_used": False, "credits_remaining": 6},
        )

    def test_same_or_blank_email_rejected(self):
        with self.assertRaises(ValueError):
            em.rename_user_email("a@x.com", "A@X.com")
        with self.assertRaises(ValueError):
            em.rename_user_email("a@x.com", "  ")

    def test_failure_rolls_back_tables_already_renamed(self):
        client = _client(submissions=[{"id": 1}], song_stats=[{"id": 1}], withdrawal_requests=[{"id": 1}])
        ws = client.table("withdrawal_requests")
        original = ws.update

        def boom(*a, **k):
            raise RuntimeError("db down")

        ws.update = boom
        with patch.object(em, "get_service_client", return_value=client):
            with self.assertRaises(em.RenameError) as ctx:
                em.rename_user_email("old@x.com", "new@x.com")
        self.assertEqual(ctx.exception.table, "withdrawal_requests")
        self.assertTrue(ctx.exception.rolled_back)
        # submissions was renamed first, then reverted back to the old address.
        self.assertEqual(client.table("submissions").last_update, {"user_email": "old@x.com"})
        ws.update = original


class PreviewTests(unittest.TestCase):
    def test_preview_counts_rows_and_reports_conflicts(self):
        client = _client(submissions=[{"id": 1}, {"id": 2}, {"id": 3}], artist_balances=[{"user_email": "x"}])
        with patch.object(em, "get_service_client", return_value=client):
            out = em.preview("old@x.com", "new@x.com")
        self.assertEqual(out["submissions"], 3)
        # fake ignores filters, so the "already under new email" probe also sees the row
        self.assertIn("_conflicts", out)
        self.assertNotIn("song_stats", out)  # empty tables omitted


if __name__ == "__main__":
    unittest.main()
