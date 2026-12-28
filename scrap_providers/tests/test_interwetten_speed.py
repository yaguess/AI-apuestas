"""Offline tests for the Interwetten capture's navigation wait and requests."""

from __future__ import annotations

import json
import unittest
from unittest import mock

from scrap_providers.providers.interwetten import scraper


class NavigationWaitTests(unittest.TestCase):
    def settle(self, reads):
        page = mock.Mock()
        with mock.patch.object(scraper, "_league_ids", side_effect=reads):
            return scraper._settled_league_ids(page), page.wait_for_timeout.call_count

    def test_moves_on_once_the_navigation_stays_the_same(self):
        self.assertEqual(self.settle([["1", "2"]] * 3), (["1", "2"], 2))

    def test_a_growing_navigation_is_not_taken_as_complete(self):
        reads = [[], ["1"], ["1"], ["1", "2"], ["1", "2"], ["1", "2"]]
        self.assertEqual(self.settle(reads), (["1", "2"], 5))

    def test_an_empty_navigation_gets_the_longest_wait(self):
        polls = scraper.LANDING_SETTLE_MS // scraper.NAVIGATION_POLL_MS
        self.assertEqual(self.settle([[]] * (polls + 1)), ([], polls))


class CompetitionRequestTests(unittest.TestCase):
    def test_documents_keep_their_competition_and_refusals_are_skipped(self):
        def answer(_, arguments):
            urls, parallel = arguments
            self.assertLessEqual(parallel, 4)
            statuses = [200, 500, 200]
            return [
                {"url": url, "status": status, "body": json.dumps({"events": [url]})}
                for url, status in zip(urls, statuses, strict=True)
            ]

        page = mock.Mock(**{"evaluate.side_effect": answer})
        documents = scraper._league_documents(page, ["7", "8", "9"])
        self.assertEqual(list(documents), ["7", "9"])
        for league_id, document in documents.items():
            self.assertTrue(document["events"][0].endswith(f"leagueId={league_id}"))


if __name__ == "__main__":
    unittest.main()
