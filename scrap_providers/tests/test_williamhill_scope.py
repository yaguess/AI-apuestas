"""Offline tests for the sports and markets the William Hill parser emits."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone

from scrap_providers.common_functions.sports import SPORTS_OF_INTEREST
from scrap_providers.providers.williamhill import parser
from scrap_providers.providers.williamhill.errors import WilliamhillParseError


def market(token: str, letters: str, price: int = 1, **fields) -> dict:
    """Build a priced market whose selections follow the given result letters."""
    names = {"H": "Alpha", "D": "Empate", "A": "Beta"}
    selections = [
        {
            "name": names[letter],
            "fbResult": letter,
            "currentPriceNum": price,
            "currentPriceDen": 1,
            "active": True,
            "displayed": True,
            "status": "A",
        }
        for letter in letters
    ]
    return {"marketGroupNameToken": token, "status": "A", "selections": selections, **fields}


def sport(sport_id: str, *markets: dict, name: str = "Alpha \u208b Beta") -> dict:
    """Build a captured sport entry holding one pre-match event."""
    event = {"name": name, "state": "PM", "markets": list(markets)}
    return {
        "sportId": sport_id,
        "document": {"competitions": [{"name": "Cup", "events": [event]}]},
    }


def parse(*sports: dict) -> list:
    """Parse a capture holding the given sport entries."""
    return parser.parse_captured_events(
        json.dumps({"sports": sports}),
        source_url="https://example.test",
        captured_at=datetime(2026, 12, 28, tzinfo=timezone.utc),
    )


def summary(quotes: list) -> list[tuple[str, str, str]]:
    """Reduce quotes to their market, selection, and price."""
    return [(quote.market, quote.selection, str(quote.odds_decimal)) for quote in quotes]


class WilliamhillMarketsTest(unittest.TestCase):
    THREE_WAY = [("1X2", "home", "2"), ("1X2", "draw", "2"), ("1X2", "away", "2")]
    TWO_WAY = [("moneyline", "home", "3"), ("moneyline", "away", "3")]

    def test_emits_both_result_markets_of_one_match(self) -> None:
        for token in ("|Money Line|", "|Match Betting (2-Way)|"):
            with self.subTest(token=token):
                quotes = parse(
                    sport("OB_SP26", market("|Match Betting|", "HDA"), market(token, "HA", 2))
                )
                self.assertEqual(self.THREE_WAY + self.TWO_WAY, summary(quotes))

    def test_keeps_the_first_market_of_each_kind(self) -> None:
        quotes = parse(
            sport(
                "OB_SP26",
                market("|Money Line|", "HA", 2),
                market("|Match Betting (2-Way)|", "HA", 5),
                market("|Match Betting|", "HDA"),
            )
        )
        self.assertEqual(self.TWO_WAY + self.THREE_WAY, summary(quotes))

    def test_unusable_market_does_not_hide_the_other_kind(self) -> None:
        quotes = parse(
            sport(
                "OB_SP26",
                market("|Match Betting|", "HDA", status="S"),
                market("|Match Betting (2-Way)|", "HA", hcapValue=1.5),
                market("|90 Minutes - 2 Up - Spain|", "HDA"),
                market("|Money Line|", "HA", 2),
            )
        )
        self.assertEqual(self.TWO_WAY, summary(quotes))


class WilliamhillSportsTest(unittest.TestCase):
    def test_every_mapped_sport_is_in_scope(self) -> None:
        self.assertLessEqual(set(parser.SPORT_BY_ID.values()), SPORTS_OF_INTEREST)

    def test_sport_out_of_scope_is_not_emitted(self) -> None:
        result = market("|Match Betting|", "HA")
        quotes = parse(sport("OB_SP999", result), sport("OB_SP24", result))
        self.assertEqual({"tennis"}, {quote.sport for quote in quotes})

    def test_unreadable_event_out_of_scope_does_not_reject_the_capture(self) -> None:
        result = market("|Match Betting|", "HA")
        quotes = parse(sport("OB_SP999", result, name="Alpha"), sport("OB_SP24", result))
        self.assertEqual(2, len(quotes))

    def test_unreadable_event_in_scope_still_rejects_the_capture(self) -> None:
        result = market("|Match Betting|", "HA")
        with self.assertRaises(WilliamhillParseError):
            parse(sport("OB_SP24", result, name="Alpha"), sport("OB_SP24", result))


if __name__ == "__main__":
    unittest.main()
