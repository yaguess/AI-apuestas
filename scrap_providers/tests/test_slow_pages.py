"""Offline tests for captures whose pages answer slowly."""

from __future__ import annotations

import unittest
from unittest import mock

from playwright.sync_api import Error, TimeoutError

from scrap_providers.providers.leovegas import scraper as leovegas
from scrap_providers.providers.paf import scraper as paf
from scrap_providers.providers.winamax import scraper as winamax


class SlowPageTests(unittest.TestCase):
    def test_leovegas_waits_for_a_late_declaration(self):
        holder, page = {}, mock.Mock()
        ticks = iter(range(1000))
        page.wait_for_timeout.side_effect = (
            lambda _: holder.update(body="{}") if next(ticks) == 60 else None
        )
        leovegas._await_declaration(page, holder)
        self.assertEqual(page.wait_for_timeout.call_count, 61)

    def test_leovegas_stops_waiting_eventually(self):
        page = mock.Mock()
        leovegas._await_declaration(page, {})
        self.assertEqual(page.wait_for_timeout.call_count, 120)

    def test_paf_reads_the_navigation_once_complete(self):
        readings = [[], [], ["tenis"], ["tenis", "voleibol"], ["tenis", "voleibol"]]
        with mock.patch.object(paf, "_sport_slugs", side_effect=readings):
            self.assertEqual(paf._await_sport_slugs(mock.Mock()), ["tenis", "voleibol"])
        with mock.patch.object(paf, "_sport_slugs", return_value=[]):
            self.assertEqual(paf._await_sport_slugs(mock.Mock()), [])

    def test_winamax_accepts_an_answered_page_only(self):
        page = mock.Mock(url=winamax.DEFAULT_URL)
        page.goto.return_value.status = 200
        page.wait_for_load_state.side_effect = TimeoutError("slow")
        self.assertTrue(winamax._goto(page, winamax.DEFAULT_URL, 1))
        page.goto.side_effect = Error("aborted")
        self.assertFalse(winamax._goto(page, winamax.DEFAULT_URL, 1))

    def test_winamax_opens_the_hub_again_until_it_shows_sports(self):
        page = mock.Mock()
        with mock.patch.object(winamax, "_goto", return_value=True) as goto:
            with mock.patch.object(winamax, "_read_sport_navigation", side_effect=[[], ["1"]]):
                self.assertEqual(winamax._open_hub(page, 1), ["1"])
        self.assertEqual(goto.call_count, 2)
        with mock.patch.object(winamax, "_goto", return_value=False):
            with self.assertRaises(winamax.WinamaxScrapeError):
                winamax._open_hub(page, 1)


if __name__ == "__main__":
    unittest.main()
