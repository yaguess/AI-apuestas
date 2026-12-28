"""Offline tests for the markets and sports LeoVegas quotes are limited to."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone

from scrap_providers.providers.leovegas import parser
from scrap_providers.providers.leovegas.errors import LeovegasParseError


def offer(label, lifetime=None, *, draw=False, odds=2500):
    types = ["OT_ONE", "OT_CROSS", "OT_TWO"] if draw else ["OT_ONE", "OT_TWO"]
    labels = {"OT_ONE": "1", "OT_CROSS": "X", "OT_TWO": "2"}
    return {
        "betOfferType": {"id": 2},
        "criterion": {"englishLabel": label, "lifetime": lifetime},
        "outcomes": [
            {"type": kind, "label": labels[kind], "odds": odds, "status": "OPEN"}
            for kind in types
        ],
    }


def parse(*offers, sport="ICE_HOCKEY", key="ice_hockey"):
    event = {"homeName": "A", "awayName": "B", "state": "NOT_STARTED", "sport": sport,
             "path": [{"termKey": key, "name": key}]}
    payload = {"coupons": {key: {"events": [{"event": event, "betOffers": list(offers)}]}}}
    return parser.parse_captured_events(
        json.dumps(payload), source_url="x", captured_at=datetime.now(timezone.utc)
    )


class LeovegasScopeTests(unittest.TestCase):
    def test_emits_one_market_of_each_kind(self):
        quotes = parse(
            offer("Moneyline - Including Overtime", "FULL_TIME_OVERTIME"),
            offer("Match Odds - Regular Time", "FULL_TIME", draw=True),
            offer("Match Odds", draw=True, odds=9000),
        )
        self.assertEqual(
            [("1X2", "home"), ("1X2", "draw"), ("1X2", "away"),
             ("moneyline", "home"), ("moneyline", "away")],
            [(quote.market, quote.selection) for quote in quotes],
        )
        self.assertEqual({"2.5"}, {str(quote.odds_decimal) for quote in quotes})

    def test_rejects_results_that_are_not_the_full_match(self):
        for label, lifetime in (
            ("Match Odds", "FIRST_HALF"), ("1st Half", None), ("Set 1", None),
            ("Period 2", None), ("Map 1", None), ("First 5 Innings", None),
            ("Draw No Bet", "FULL_TIME"), ("Series Winner", None), ("To Qualify", None),
        ):
            with self.subTest(label=label), self.assertRaises(LeovegasParseError):
                parse(offer(label, lifetime))

    def test_keeps_the_full_match_labels_seen_in_captures(self):
        for label, lifetime in (
            ("Full Time", "FULL_TIME"), ("Match Odds - Regular Time", "FULL_TIME"),
            ("Moneyline - Including Overtime", "FULL_TIME_OVERTIME"),
            ("Including Overtime", "FULL_TIME_OVERTIME"), ("Match Odds", None),
            ("Bout Odds", None), ("Match Winner", None), ("Tie Winner", None),
            ("Regular Time", None),
        ):
            with self.subTest(label=label):
                self.assertEqual(2, len(parse(offer(label, lifetime))))

    def test_drops_sports_out_of_scope(self):
        for sport in ("CYCLING", "FORMULA_1", "YACHTING", "OLYMPIC_GAMES"):
            with self.subTest(sport=sport), self.assertRaises(LeovegasParseError):
                parse(offer("Match Odds"), sport=sport, key=sport.lower())

    def test_resolves_unmapped_codes_from_the_breadcrumb(self):
        for sport, key, expected in (
            ("DOTA", "esports", "esports"),
            ("AUSTRALIAN_RULES", "australian_rules", "australian_football"),
            ("BANDY", "bandy", "bandy"),
        ):
            with self.subTest(sport=sport):
                self.assertEqual(expected, parse(offer("Match Odds"), sport=sport, key=key)[0].sport)


if __name__ == "__main__":
    unittest.main()
