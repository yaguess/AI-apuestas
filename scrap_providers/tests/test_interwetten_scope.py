"""Offline tests for the markets and sports Interwetten quotes are limited to."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone

from scrap_providers.providers.interwetten import parser as interwetten
from scrap_providers.providers.interwetten.errors import InterwettenParseError


def event(sport_id: int, *tips: str, name: str = "Partido", league_id: int = 1) -> dict:
    """Build a pre-match event between A and B with one main market."""
    outcomes = [
        {"tip": tip, "odd": 2.5, "row": 1, "column": column}
        for column, tip in enumerate(tips, start=1)
    ]
    return {
        "sportId": sport_id,
        "leagueId": league_id,
        "name": "A - B",
        "isLive": False,
        "teams": {"playerOne": "A", "playerTwo": "B"},
        "mainMarket": {"name": name, "isMainMarket": True, "outcomes": outcomes},
    }


def parse(*events: dict, sport_name: str = "") -> list:
    """Parse events through the public capture parser."""
    document = {"sport": {"name": sport_name}, "events": list(events)}
    return interwetten.parse_captured_events(
        json.dumps({"leagues": {"1": document}}),
        source_url="https://www.interwetten.es/es/apuestas-deportivas",
        captured_at=datetime(2026, 12, 28, tzinfo=timezone.utc),
    )


class SportScopeTests(unittest.TestCase):
    """Only the sports listed in the README are emitted."""

    def test_out_of_scope_sports_are_dropped(self) -> None:
        for sport_id in (12, 200, 1001, 1004, 1040, 1057, 1090):
            with self.subTest(sport_id=sport_id):
                quotes = parse(event(sport_id, "1", "2"), event(11, "1", "2"))
                self.assertEqual({"tennis"}, {quote.sport for quote in quotes})

    def test_unmapped_sport_is_dropped(self) -> None:
        with self.assertRaises(InterwettenParseError):
            parse(event(99999, "1", "2"), sport_name="Política")

    def test_unreadable_out_of_scope_event_does_not_reject_the_capture(self) -> None:
        race = {**event(1004, "1", "2"), "teams": {}, "name": "Tour de France"}
        self.assertEqual(2, len(parse(race, event(11, "1", "2"))))

    def test_rugby_league_competitions_are_not_rugby_union(self) -> None:
        for league_id in (405395, 405396, 405746, 408209):
            with self.subTest(league_id=league_id):
                quotes = parse(event(1003, "1", "X", "2", league_id=league_id))
                self.assertEqual({"rugby_league"}, {quote.sport for quote in quotes})
        quotes = parse(event(1003, "1", "X", "2", league_id=405453))
        self.assertEqual({"rugby_union"}, {quote.sport for quote in quotes})


class MarketScopeTests(unittest.TestCase):
    """Only full-match 1X2 and moneyline markets are emitted."""

    def test_result_markets(self) -> None:
        self.assertEqual({"1X2"}, {q.market for q in parse(event(10, "1", "X", "2"))})
        self.assertEqual({"moneyline"}, {q.market for q in parse(event(15, "1", "2"))})

    def test_other_markets_are_ignored(self) -> None:
        others = (
            event(10, "1", "X", "2", name="1ª parte"),
            event(10, " ", " ", name="Ganador"),
        )
        self.assertEqual(2, len(parse(*others, event(15, "1", "2"))))


if __name__ == "__main__":
    unittest.main()
