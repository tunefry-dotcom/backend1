"""DELETE /admin/submissions R2 cleanup — regression tests for the incident
where files of *surviving* submissions were deleted from R2.

Root cause: the "still referenced" scan was a bare select().execute(), which
PostgREST caps at 1000 rows. With 3000+ submissions, keys referenced only by
rows past the first page looked orphaned and were wiped when a duplicate
submission sharing the same {artist}/{release} key was deleted.
"""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import PropertyMock, patch

from app.core.config import Settings
from app.core.r2_client import build_key
from app.modules.admin import router as admin_router
from tests.fakes import FakeClient, FakeQuery, FakeResult

SHARED = "artist/song/cover_art.jpg"
UNSHARED = "artist/other/cover_art.jpg"


class SubmissionsQuery(FakeQuery):
    """FakeQuery plus the two calls delete_submissions needs: ``in_`` (filters
    the next execute to the given ids) and ``delete`` (removes them)."""

    def __init__(self, data):
        super().__init__(data)
        self._in_ids = None
        self._deleting = False
        self.fail_on_order = False

    def in_(self, column, values):
        self._in_ids = set(values)
        return self

    def delete(self):
        self._deleting = True
        return self

    def order(self, *a, **k):
        if self.fail_on_order:  # only the survivor scan orders its query
            raise RuntimeError("simulated PostgREST failure")
        return self

    def execute(self):
        ids, deleting = self._in_ids, self._deleting
        self._in_ids, self._deleting = None, False
        if ids is None:
            if getattr(self, "_range", None) is None:
                # PostgREST's silent default cap on an un-paged select — the
                # exact behaviour that caused the incident.
                self._range = (0, 999)
            return super().execute()
        if deleting:
            self._data = [r for r in self._data if r["id"] not in ids]
            return super().execute()
        self._range = None
        return FakeResult([r for r in self._data if r["id"] in ids])


def _rows(n_filler: int) -> list[dict]:
    """n_filler legacy rows (no keys), then the survivor sharing SHARED at the
    very end (past row 1000), then the two rows the admin will delete."""
    rows = [{"id": f"filler-{i:05d}", "data": {}} for i in range(n_filler)]
    rows.append({"id": "survivor", "data": {"cover_art_key": SHARED}})
    rows.append({"id": "dup", "data": {"cover_art_key": SHARED}})
    rows.append({"id": "lonely", "data": {"cover_art_key": UNSHARED}})
    return rows


class DeleteSubmissionsR2CleanupTests(unittest.TestCase):
    def _run(self, query: SubmissionsQuery, ids: list[str]) -> list:
        deleted: list = []
        client = FakeClient({"submissions": query})
        with patch.object(admin_router, "get_service_client", return_value=client), \
             patch.object(admin_router, "delete_keys", side_effect=lambda keys: deleted.extend(keys)), \
             patch.object(Settings, "r2_enabled", new_callable=PropertyMock, return_value=True):
            result = asyncio.run(admin_router.delete_submissions(admin_router.DeleteBody(ids=ids)))
        self.assertEqual(result["deleted"], len(ids))
        return deleted

    def test_shared_key_with_survivor_past_row_1000_is_kept(self):
        deleted = self._run(SubmissionsQuery(_rows(1500)), ["dup"])
        self.assertNotIn(SHARED, deleted)

    def test_unshared_key_is_deleted(self):
        deleted = self._run(SubmissionsQuery(_rows(1500)), ["dup", "lonely"])
        self.assertEqual(deleted, [UNSHARED])

    def test_survivor_scan_failure_deletes_nothing(self):
        query = SubmissionsQuery(_rows(10))
        query.fail_on_order = True
        deleted = self._run(query, ["lonely"])
        self.assertEqual(deleted, [])

    def test_all_referenced_keys_reads_every_page(self):
        client = FakeClient({"submissions": SubmissionsQuery(_rows(2500))})
        self.assertEqual(admin_router._all_referenced_keys(client), {SHARED, UNSHARED})


class BuildKeyUniquenessTests(unittest.TestCase):
    def test_legacy_shape_unchanged_without_unique_id(self):
        self.assertEqual(build_key("Vextro", "Badhta Kaanta", "cover_art", ".jpg"),
                         "vextro/badhta_kaanta/cover_art.jpg")

    def test_unique_id_separates_resubmits_of_same_title(self):
        a = build_key("Vextro", "Badhta Kaanta", "audio", ".wav", unique_id="ab12cd34")
        b = build_key("Vextro", "Badhta Kaanta", "audio", ".wav", unique_id="ef56ab78")
        self.assertEqual(a, "vextro/badhta_kaanta_ab12cd34/audio.wav")
        self.assertNotEqual(a, b)

    def test_unique_id_is_sanitized(self):
        key = build_key("A", "B", "audio", ".wav", track_number=2, unique_id="../X Y")
        self.assertEqual(key, "a/b_x_y/track_02.wav")


if __name__ == "__main__":
    unittest.main()
