"""Offline tests for the markets and sports Betsson quotes are limited to."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from scrap_providers.common_functions.sports import is_sport_of_interest
from scrap_providers.providers.betsson.errors import BetssonParseError
from scrap_providers.providers.betsson.parser import SPORT_BY_SLUG, parse_captured_events

THREE_WAY = {"home": "2.10", "draw": "3.40", "away": "3.30"}
TWO_WAY = {"home": "1.50", "away": "2.60"}


def market(code: str, prices: dict[str, str]) -> str:
    """Render one market of an event row."""
    selections = "".join(
        f'<obg-selection-container selection-id="s-m-1-{code}-{outcome}">'
        f'<span test-id="odds">{price}</span></obg-selection-container>'
        for outcome, price in prices.items()
    )
    return (
        f'<obg-event-row-market-container market-id="m-1-{code}">{selections}'
        "</obg-event-row-market-container>"
    )


def group(sport: str, *markets: str, players: tuple[str, ...] = ("A", "B")) -> str:
    """Render one captured event group."""
    names = "".join(f'<i test-id="event-info.participant-name">{name}</i>' for name in players)
    return (
        f'<div data-betsson-group="" data-betsson-sport="{sport}"><obg-event-row-container>'
        '<time test-id="event-countdown.time" datetime="2026-12-29">29 dic, 18:30</time>'
        f"{names}{''.join(markets)}</obg-event-row-container></div>"
    )


def parse(*groups: str) -> list[tuple[str, str, str, str]]:
    """Parse captured groups into sport, market, selection, and price."""
    quotes = parse_captured_events(
        "".join(groups),
        source_url="https://www.betsson.es/apuestas-deportivas",
        captured_at=datetime(2026, 12, 28, tzinfo=timezone.utc),
    )
    return [(q.sport, q.market, q.selection, str(q.odds_decimal)) for q in quotes]


class BetssonScopeTests(unittest.TestCase):
    THREE_WAY_ROWS = [("ice_hockey", "1X2", key, odds) for key, odds in THREE_WAY.items()]
    TWO_WAY_ROWS = [("ice_hockey", "moneyline", key, odds) for key, odds in TWO_WAY.items()]

    def test_both_result_markets_are_kept(self) -> None:
        row = group("hockey-sobre-hielo", market("MW3W", THREE_WAY), market("MW2W", TWO_WAY))
        self.assertEqual(self.THREE_WAY_ROWS + self.TWO_WAY_ROWS, parse(row))

    def test_first_market_of_each_kind_wins(self) -> None:
        later = market("ESMW2W", {"home": "9.00", "away": "9.00"})
        row = group("hockey-sobre-hielo", market("MW2W", TWO_WAY), later)
        self.assertEqual(self.TWO_WAY_ROWS, parse(row))

    def test_incomplete_market_does_not_hide_the_other(self) -> None:
        partial = market("MW3W", {**THREE_WAY, "draw": "-"})
        row = group("hockey-sobre-hielo", partial, market("MW2W", TWO_WAY))
        self.assertEqual(self.TWO_WAY_ROWS, parse(row))

    def test_other_markets_are_skipped(self) -> None:
        row = group("hockey-sobre-hielo", market("HCP2W", TWO_WAY), market("MW2W", TWO_WAY))
        self.assertEqual(self.TWO_WAY_ROWS, parse(row))

    def test_sports_out_of_scope_are_dropped(self) -> None:
        wanted = group("hockey-sobre-hielo", market("MW2W", TWO_WAY))
        for slug in ("formula-1", "deportes-de-motor", "speedway", "deportes-de-invierno", "kabaddi"):
            with self.subTest(slug=slug):
                other = group(slug, market("MW2W", TWO_WAY))
                self.assertEqual(self.TWO_WAY_ROWS, parse(other, wanted))
                with self.assertRaises(BetssonParseError):
                    parse(other)

    def test_every_other_mapped_sport_is_in_scope(self) -> None:
        outside = {sport for sport in SPORT_BY_SLUG.values() if not is_sport_of_interest(sport)}
        self.assertEqual({"formula_1", "motorsports", "speedway", "winter_sports"}, outside)


if __name__ == "__main__":
    unittest.main()
