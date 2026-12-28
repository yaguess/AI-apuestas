"""Offline tests for how Tonybet result markets are chosen per sport."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from scrap_providers.providers.tonybet import parser

DECLARED = parser._ResultMarket(market_id=1, outcome_ids=("1", "2", "3"))
DEFAULT = parser._ResultMarket(market_id=2, outcome_ids=("4", "5"))
CAPTURE = parser._CaptureContext(
    source_url="x", captured_at=datetime.now(timezone.utc), raw_file=""
)


def context(sport_id, default=DEFAULT):
    items = [] if sport_id is None else [{parser.SPORT_ID_FIELD: sport_id}]
    markets = parser._ResultMarkets(by_sport={"7": DECLARED}, default=default)
    return parser._sport_context("alias", {parser.ITEMS_KEY: items}, markets, CAPTURE)


class SportContextTests(unittest.TestCase):
    def test_declared_market_wins_over_default(self):
        self.assertEqual(context(7).result, DECLARED)

    def test_undeclared_sport_uses_default(self):
        self.assertEqual(context(8).result, DEFAULT)

    def test_sport_without_events_or_market_is_skipped(self):
        self.assertIsNone(context(None))
        self.assertIsNone(context(8, default=None))


if __name__ == "__main__":
    unittest.main()
