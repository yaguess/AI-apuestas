"""Offline tests for Betfair pages that hold no match prices."""

from __future__ import annotations

import unittest
from unittest import mock

from scrap_providers.providers.betfair import scraper as betfair

FOOTER = '{"data": {"__typename":"RegulatoryCard"}}'


class EmptyPageTests(unittest.TestCase):
    def test_competition_is_rendered_once_its_footer_arrives(self):
        page = mock.Mock(url=f"{betfair.LINK_BASE_URL}tenis/copa/c-1")
        self.assertFalse(betfair._page_is_rendered(page, ["{}"]))
        self.assertTrue(betfair._page_is_rendered(page, ["{}", FOOTER]))

    def test_sport_page_still_needs_its_own_links(self):
        page = mock.Mock(url=f"{betfair.LINK_BASE_URL}tenis/s-2")
        page.evaluate.return_value = ["golf/open/c-2"]
        self.assertFalse(betfair._page_is_rendered(page, [FOOTER]))
        page.evaluate.return_value = ["tenis/copa/c-1"]
        self.assertTrue(betfair._page_is_rendered(page, []))

    def test_only_a_failed_load_is_opened_again(self):
        for is_complete, expected in ((True, 1), (False, 2)):
            visit = betfair.PageVisit(cards=[], links=[], is_complete=is_complete)
            with mock.patch.object(betfair, "_visit_page", return_value=visit) as opened:
                betfair._PageWalk(mock.Mock(), 1).visit("page")
            self.assertEqual(expected, opened.call_count)


if __name__ == "__main__":
    unittest.main()
