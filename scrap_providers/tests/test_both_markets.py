"""Offline tests for matches that price both the 1X2 and the 12 market."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scrap_providers.providers.luckia import parser as luckia
from scrap_providers.providers.olybet import parser as olybet
from surebet.find_arbitrage import latest_quotes


class BothMarketsTests(unittest.TestCase):
    def test_olybet_keeps_the_first_market_of_each_kind(self):
        event = {"markets": [{"order": 3}, {"order": 1}, {"order": 2}]}
        two, other_two, three = [{}, {}], [{"late": 1}, {}], [{}, {}, {}]
        with mock.patch.object(olybet, "_market_selections", side_effect=[other_two, two, three]):
            self.assertEqual([two, three], olybet._result_selections(event, "a", "b"))

    def test_luckia_keeps_the_first_market_of_each_kind(self):
        results = [("1X2", (), [1]), ("moneyline", (), [2]), ("moneyline", (), [3])]
        with mock.patch.object(luckia, "_priced_results", return_value=results):
            self.assertEqual(results[:2], luckia._result_markets(mock.Mock(), {}))
        with mock.patch.object(luckia, "_priced_results", return_value=None):
            self.assertEqual([], luckia._result_markets(mock.Mock(), {}))

    def test_calculator_keeps_both_markets_of_one_site(self):
        prices = {"1X2": ("home", "draw", "away"), "moneyline": ("home", "away")}
        rows = [
            {"sport": "boxing", "home_team": "A", "away_team": "B", "provider": "bwin",
             "market": market, "selection": selection, "odds_decimal": "2.5"}
            for market, selections in prices.items()
            for selection in selections
        ]
        with tempfile.TemporaryDirectory() as folder:
            quotes = Path(folder) / "quotes"
            quotes.mkdir()
            lines = "\n".join(json.dumps(row) for row in rows)
            (quotes / "bwin.jsonl").write_text(lines, encoding="utf-8")
            self.assertEqual(5, len(latest_quotes(Path(folder))))


if __name__ == "__main__":
    unittest.main()
