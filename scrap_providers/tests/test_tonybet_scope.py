"""Offline tests for the markets and sports Tonybet quotes are limited to."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone

from scrap_providers.providers.tonybet import parser
from scrap_providers.providers.tonybet.errors import TonybetParseError


def market(market_id, *labels, **extra):
    """Build a market usable both as a declaration and as a priced market."""
    outcomes = [
        {"id": market_id * 10 + index, "fullName": label, "active": 1, "odds": 2.5}
        for index, label in enumerate(labels)
    ]
    return {"id": market_id, "status": 1, "outcomes": outcomes, **extra}


THREE_WAY = market(1, "1", "X", "2")
WINNER = market(2, "1", "2")
DRAW_NO_BET = market(3, "1", "2")
YES_NO = market(4, "Sí", "No")
HALF = market(5, "1", "X", "2")
HANDICAP = market(6, "1", "2", metaData={"isHandicap": True})


def config(full_match, base=(), **periods):
    """Build a sport configuration from the markets of each sport."""
    sections = {"0": full_match, **{key[1:]: value for key, value in periods.items()}}
    markets = {
        key: {sport: {"markets": list(entry)} for sport, entry in section.items()}
        for key, section in sections.items()
    }
    markets["base"] = {"markets": list(base)}
    return {"markets": markets}


def document(alias, sport_id, *priced):
    """Build the captured document of a sport offering one event."""
    return {
        "alias": alias,
        "items": [{"id": 9, "sportId": sport_id, "competitor1Id": 1, "competitor2Id": 2}],
        "relations": {
            "competitors": [{"id": 1, "name": "A"}, {"id": 2, "name": "B"}],
            "odds": {"9": list(priced)},
        },
    }


def parse(sport_config, *sports):
    """Return the sport, market, and selection of every parsed quote."""
    payload = json.dumps({"sports": sports, "sportConfig": sport_config})
    quotes = parser.parse_captured_events(
        payload, source_url="x", captured_at=datetime.now(timezone.utc)
    )
    return [(quote.sport, quote.market, quote.selection) for quote in quotes]


def expected(sport, *markets):
    """Return the rows of fully priced result markets."""
    selections = {"1X2": ("home", "draw", "away"), "moneyline": ("home", "away")}
    return [(sport, name, selection) for name in markets for selection in selections[name]]


class MarketScopeTests(unittest.TestCase):
    def test_both_results_of_a_match_are_emitted(self):
        declared = config({"1": [THREE_WAY, HANDICAP, WINNER], "2": [WINNER]})
        rows = parse(declared, document("ice-hockey", 1, WINNER, THREE_WAY))
        self.assertEqual(expected("ice_hockey", "1X2", "moneyline"), rows)

    def test_two_way_result_is_kept_when_the_three_way_is_suspended(self):
        declared = config({"1": [THREE_WAY, WINNER], "2": [WINNER]})
        suspended = {**THREE_WAY, "status": 0}
        rows = parse(declared, document("ice-hockey", 1, suspended, WINNER))
        self.assertEqual(expected("ice_hockey", "moneyline"), rows)

    def test_draw_no_bet_is_not_a_second_result(self):
        declared = config({"1": [THREE_WAY, DRAW_NO_BET], "2": [WINNER]})
        rows = parse(declared, document("football", 1, THREE_WAY, DRAW_NO_BET))
        self.assertEqual(expected("football", "1X2"), rows)

    def test_yes_no_market_is_not_a_result(self):
        declared = config({"1": [YES_NO, WINNER]})
        rows = parse(declared, document("tennis", 1, YES_NO, WINNER))
        self.assertEqual(expected("tennis", "moneyline"), rows)

    def test_base_market_of_a_partial_period_is_not_the_default(self):
        declared = config({"1": [WINNER]}, base=[HALF, THREE_WAY], p1={"1": [HALF]})
        rows = parse(declared, document("bandy", 7, HALF, THREE_WAY))
        self.assertEqual(expected("bandy", "1X2"), rows)


class SportScopeTests(unittest.TestCase):
    def test_other_sports_are_left_out_without_failing_the_capture(self):
        declared = config({"1": [WINNER]})
        cycling, unread = document("cycling", 1, WINNER), document("politics", 8, WINNER)
        rows = parse(declared, cycling, unread, document("tennis", 1, WINNER))
        self.assertEqual(expected("tennis", "moneyline"), rows)

    def test_capture_of_other_sports_only_is_rejected(self):
        with self.assertRaises(TonybetParseError):
            parse(config({"1": [WINNER]}), document("cycling", 1, WINNER))

    def test_mapped_sports_are_in_scope_except_cycling(self):
        outside = {s for s in parser.SPORT_BY_ALIAS.values() if not parser.is_sport_of_interest(s)}
        self.assertEqual({"cycling"}, outside)


if __name__ == "__main__":
    unittest.main()
