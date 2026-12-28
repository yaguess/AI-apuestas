"""Offline tests for the markets and sports OlyBet quotes are limited to."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone

from scrap_providers.common_functions.sports import SPORTS_OF_INTEREST
from scrap_providers.providers.olybet import parser as olybet
from scrap_providers.providers.olybet.errors import OlybetParseError

PLAIN_WINNER = "¿Quién ganará el partido?"
OVERTIME_WINNER = "¿Quién ganará el partido? (Prórroga incluida)"
OUT_OF_SCOPE = {"cycling", "motorsport", "alpine_skiing", "biathlon", "special"}


def market(label: str, *names: str, kind: str = "moneyline", order: int = 1) -> dict:
    """Build a priced OlyBet market."""
    selections = [{"label": name, "odds": 2.5} for name in names]
    return {
        "selection_order_type": kind,
        "order": order,
        "bets": [{"label": label, "selections": selections}],
    }


def event(sport_id: int, *markets: dict, sport_label: str = "") -> dict:
    """Build a pre-match OlyBet event between A and B."""
    return {
        "state": "pm",
        "sport": {"id": sport_id, "label": sport_label},
        "actors": [{"type": "home", "label": "A"}, {"type": "away", "label": "B"}],
        "markets": list(markets),
    }


def parse(*events: dict) -> list:
    """Parse events through the public capture parser."""
    payload = {"pages": {"/es/x": {"prematch_event_list": {"events": list(events)}}}}
    return olybet.parse_captured_events(
        json.dumps(payload),
        source_url="https://apuestas.olybet.es/es",
        captured_at=datetime(2026, 12, 28, tzinfo=timezone.utc),
    )


class OlybetScopeTest(unittest.TestCase):
    def test_only_sports_of_interest_are_quoted(self) -> None:
        events = [event(key, market(PLAIN_WINNER, "A", "B")) for key in olybet.SPORT_BY_ID]
        expected = set(olybet.SPORT_BY_ID.values()) - OUT_OF_SCOPE
        self.assertEqual(expected, {quote.sport for quote in parse(*events)})

    def test_every_other_mapped_sport_is_listed(self) -> None:
        self.assertEqual(OUT_OF_SCOPE, set(olybet.SPORT_BY_ID.values()) - SPORTS_OF_INTEREST)

    def test_unknown_sport_is_not_quoted(self) -> None:
        with self.assertRaises(OlybetParseError):
            parse(event(9999, market(PLAIN_WINNER, "A", "B"), sport_label="Política"))

    def test_both_full_match_markets_are_quoted(self) -> None:
        quotes = parse(
            event(
                10,
                market(PLAIN_WINNER, "A", "Empate", "B", kind="1x2"),
                market(OVERTIME_WINNER, "A", "B", order=2),
            )
        )
        self.assertEqual(
            [("1X2", "home"), ("1X2", "draw"), ("1X2", "away"),
             ("moneyline", "home"), ("moneyline", "away")],
            [(quote.market, quote.selection) for quote in quotes],
        )

    def test_other_questions_are_not_quoted(self) -> None:
        for label in ("¿Quién ganará la 1ª parte?", f"{PLAIN_WINNER} (Empate anula apuesta)"):
            with self.subTest(label), self.assertRaises(OlybetParseError):
                parse(event(13, market(label, "A", "B")))


if __name__ == "__main__":
    unittest.main()
