"""Offline tests for the markets and sports Betfair quotes are limited to."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone

from scrap_providers.providers.betfair.errors import BetfairParseError
from scrap_providers.providers.betfair.parser import parse_captured_events, resolve_sport

THREE_WAY = ("HOME", "DRAW", "AWAY")
TWO_WAY = ("HOME", "AWAY")


def card(sport: str, market_type: str, roles: tuple[str, ...], unpriced: str = "") -> dict:
    """Build an event card, leaving one declared role out of the priced runners."""
    market = {
        "marketType": market_type,
        "marketStatus": "OPEN",
        "inplay": False,
        "runners": [{"selectionId": role, "resultType": role} for role in roles],
        "sportsbookRunners": [
            {
                "selectionId": role,
                "name": role.title(),
                "runnerStatus": "ACTIVE",
                "handicap": 0,
                "odds": {"decimal": 2.5},
            }
            for role in roles
            if role != unpriced
        ],
    }
    return {
        "urn": f"{sport}:{market_type}",
        "sportevent": {"name": "Alfa v Beta", "sport": {"sportId": 999, "name": sport}},
        "fixture": {"runnerNames": {"home": "Alfa", "away": "Beta"}},
        "displayRunners": {"sportsbook": {"market": market}},
    }


def parse(*cards: dict) -> list[tuple[str, str, str]]:
    """Parse cards into the sport, market, and selection of each quote."""
    quotes = parse_captured_events(
        json.dumps({"coupons": [{"url": "u", "cards": list(cards)}]}),
        source_url="https://example.test",
        captured_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    return [(quote.sport, quote.market, quote.selection) for quote in quotes]


class MarketScopeTests(unittest.TestCase):
    def test_event_with_both_result_markets_yields_each_once(self):
        three_way = card("Hockey Hielo", "MATCH_ODDS", THREE_WAY)
        two_way = card("Hockey Hielo", "MONEY_LINE", TWO_WAY)
        self.assertEqual(
            [("ice_hockey", "1X2", name) for name in ("home", "draw", "away")]
            + [("ice_hockey", "moneyline", name) for name in ("home", "away")],
            parse(three_way, two_way, three_way, two_way),
        )

    def test_other_market_types_are_not_quoted(self):
        for market_type in ("FULL_TIME_RESULT_-_2_UP", "DRAW_NO_BET", "HALF_TIME"):
            with self.subTest(market_type), self.assertRaises(BetfairParseError):
                parse(card("Fútbol", market_type, THREE_WAY))

    def test_three_way_result_without_its_draw_is_not_a_moneyline(self):
        with self.assertRaises(BetfairParseError):
            parse(card("Fútbol", "MATCH_ODDS", THREE_WAY, unpriced="DRAW"))


class SportScopeTests(unittest.TestCase):
    def test_other_sports_are_not_quoted(self):
        tennis = card("Tenis", "MATCH_ODDS", TWO_WAY)
        others = [card(name, "MATCH_ODDS", TWO_WAY) for name in ("Ciclismo", "Motor", "Política")]
        self.assertEqual({"tennis"}, {sport for sport, _, _ in parse(*others, tennis)})

    def test_unreadable_card_of_another_sport_does_not_stop_the_parse(self):
        politics = card("Política", "MATCH_ODDS", TWO_WAY)
        politics["fixture"] = {}
        politics["sportevent"]["name"] = "Elecciones"
        self.assertEqual(2, len(parse(politics, card("Tenis", "MATCH_ODDS", TWO_WAY))))

    def test_unmapped_label_uses_the_shared_identifier_form(self):
        self.assertEqual("rugby_union", resolve_sport(999, "Rugby Union"))


if __name__ == "__main__":
    unittest.main()
