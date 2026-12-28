"""Offline tests for the markets and sports Dafabet quotes are limited to."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone

from scrap_providers.providers.dafabet.errors import DafabetParseError
from scrap_providers.providers.dafabet.parser import parse_captured_events

THREE_WAY = (("Home", 2.5), ("Empate", 3.5), ("Away", 2.6))
TWO_WAY = (("Home", 1.8), ("Away", 2.0))


def market(label, op, period, outcomes):
    return {
        "description": label,
        "period": {"fullAbbreviation": period, "periodType": {"op": op}},
        "outcomes": [
            {
                "description": name,
                "ordinalPosition": position,
                "consolidatedPrice": {"currentPrice": {"decimal": price}},
            }
            for position, (name, price) in enumerate(outcomes, start=1)
        ],
    }


def event(code, *markets, slug="1-any", opponents=("Home", "Away")):
    return {
        "sportCode": code,
        "eventPaths": [{"description": "Deporte", "slug": slug}],
        "opponents": [{"description": name} for name in opponents],
        "markets": list(markets),
    }


def parse(*events):
    return parse_captured_events(
        json.dumps({"sports": {"1": list(events)}}),
        source_url="https://example.test",
        captured_at=datetime(2026, 12, 28, tzinfo=timezone.utc),
    )


class DafabetScopeTests(unittest.TestCase):
    def assert_no_quotes(self, *events):
        with self.assertRaisesRegex(DafabetParseError, "No result-market quotes"):
            parse(*events)

    def test_regular_time_1x2_is_kept_without_a_main_period(self):
        for code, period in (("ICEH", "FT"), ("HAND", "60")):
            with self.subTest(code=code):
                quotes = parse(event(code, market("Resultado", 2, period, THREE_WAY)))
                self.assertEqual(["1X2"] * 3, [quote.market for quote in quotes])

    def test_partial_periods_are_never_published(self):
        self.assert_no_quotes(
            event("FOOT", market("Resultado", 2, "1H", THREE_WAY)),
            event("BASK", market("H2H", 4, "Q1", TWO_WAY)),
            event("CRIC", market("H2H", 2, "S1", TWO_WAY)),
        )

    def test_two_way_result_of_regular_time_is_not_a_moneyline(self):
        self.assert_no_quotes(
            event("BASK", market("H2H", 2, "RT", TWO_WAY)),
            event("FOOT", market("H2H", 1, "FT", TWO_WAY)),
        )

    def test_both_markets_are_emitted_once(self):
        quotes = parse(
            event(
                "ICEH",
                market("Resultado", 2, "FT", THREE_WAY),
                market("H2H", 1, "M", TWO_WAY),
                market("H2H", 1, "M", (("Home", 1.1), ("Away", 5.0))),
            )
        )
        found = {(quote.market, quote.selection): float(quote.odds_decimal) for quote in quotes}
        self.assertEqual(5, len(quotes))
        self.assertEqual(1.8, found["moneyline", "home"])
        self.assertEqual(3.5, found["1X2", "draw"])

    def test_toss_is_not_a_result(self):
        self.assert_no_quotes(event("CRIC", market("Who Will Win The Toss?", 1, "MT", TWO_WAY)))

    def test_sports_out_of_scope_are_skipped_even_without_participants(self):
        winner = market("H2H", 1, "M", TWO_WAY)
        quotes = parse(
            event("MOTO", winner, opponents=()),
            event("POLI", winner),
            event("TENN", winner),
        )
        self.assertEqual({"tennis"}, {quote.sport for quote in quotes})

    def test_unknown_code_is_named_from_its_route(self):
        quotes = parse(event("ZZZZ", market("H2H", 1, "M", TWO_WAY), slug="99-water-polo"))
        self.assertEqual({"water_polo"}, {quote.sport for quote in quotes})


if __name__ == "__main__":
    unittest.main()
