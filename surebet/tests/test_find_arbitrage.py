"""Offline tests for the opportunity profitability filter."""

import unittest

from surebet.find_arbitrage import find_opportunities


def quotes(home: str, draw: str, away: str) -> list[dict]:
    prices = (("home", home, "paf"), ("draw", draw, "paf"), ("away", away, "bwin"))
    return [
        {"sport": "football", "home_team": "one", "away_team": "two", "market": "1X2",
         "selection": selection, "odds_decimal": odds, "provider": provider,
         "captured_at": "2026-12-27T14:00:00+00:00"}
        for selection, odds, provider in prices
    ]


class ProfitFilterTests(unittest.TestCase):
    def test_profitable_after_rounding_is_kept(self):
        self.assertEqual(len(find_opportunities(quotes("2.28", "3.5", "4.30"))), 1)

    def test_loss_after_rounding_is_dropped(self):
        self.assertEqual(find_opportunities(quotes("6.00", "3.35", "1.87")), [])

    def test_break_even_after_rounding_is_dropped(self):
        self.assertEqual(find_opportunities(quotes("6.60", "4.50", "1.60")), [])


if __name__ == "__main__":
    unittest.main()
