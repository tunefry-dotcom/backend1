"""home/schemas.py: hero card + site numbers default safely (un-migrated rows)."""

from __future__ import annotations

import unittest

from app.modules.home.schemas import HomeContent


class HomeContentDefaultsTests(unittest.TestCase):
    def test_missing_null_and_empty_use_defaults(self):
        for kwargs in ({}, {"hero_card": None, "site_numbers": None}, {"hero_card": {}, "site_numbers": {}}):
            h = HomeContent(**kwargs)
            self.assertEqual(h.hero_card.song_title, "Midnight Frequencies")
            self.assertEqual(h.site_numbers.platforms, "100+")
            self.assertEqual(h.site_numbers.artists, "3K+")

    def test_partial_override_keeps_other_defaults(self):
        h = HomeContent(hero_card={"song_title": "New Song"}, site_numbers={"artists": "5K+"})
        self.assertEqual(h.hero_card.song_title, "New Song")
        self.assertEqual(h.hero_card.artist_name, "Krantiveer")
        self.assertEqual(h.site_numbers.artists, "5K+")
        self.assertEqual(h.site_numbers.platforms, "100+")


if __name__ == "__main__":
    unittest.main()
