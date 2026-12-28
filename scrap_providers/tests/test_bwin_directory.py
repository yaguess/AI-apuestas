"""Offline tests for opening the Bwin sport directory on a slow computer."""

from __future__ import annotations

import unittest
from unittest import mock

from playwright.sync_api import Error, TimeoutError

from scrap_providers.providers.bwin import scraper

URL = f"{scraper.BASE_URL}{scraper.SPORT_DIRECTORY_PATH}"


def page(*, url=URL, status=200, goto=None, load=None):
    fake = mock.Mock(url=url)
    fake.goto.side_effect = goto
    fake.goto.return_value = mock.Mock(status=status)
    fake.wait_for_load_state.side_effect = load
    return fake


class DirectoryTests(unittest.TestCase):
    def test_answered_page_that_is_still_loading_counts_as_open(self):
        self.assertTrue(scraper._goto(page(load=TimeoutError("slow")), URL, 1))

    def test_unanswered_refused_or_aborted_page_does_not(self):
        self.assertFalse(scraper._goto(page(url="about:blank", goto=TimeoutError("x")), URL, 1))
        self.assertFalse(scraper._goto(page(status=403), URL, 1))
        self.assertFalse(scraper._goto(page(goto=Error("aborted")), URL, 1))

    def discover(self, outcomes):
        with (
            mock.patch.object(scraper, "_open_page", side_effect=outcomes) as opened,
            mock.patch.object(scraper, "_reveal_lists"),
            mock.patch.object(scraper, "_page_links", return_value=["x"]),
            mock.patch.object(scraper, "sport_routes_from", return_value=["tenis-5"]),
        ):
            try:
                return scraper._discover_routes(mock.Mock(), 1), opened.call_count
            except scraper.BwinScrapeError:
                return None, opened.call_count

    def test_directory_is_retried_then_reported(self):
        self.assertEqual(self.discover([True]), (["tenis-5"], 1))
        self.assertEqual(self.discover([False, False, True]), (["tenis-5"], 3))
        self.assertEqual(self.discover([False] * 3), (None, 3))


if __name__ == "__main__":
    unittest.main()
