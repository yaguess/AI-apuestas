"""Offline tests for the markets and sports Sportium quotes may cover."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from scrap_providers.providers.sportium.errors import SportiumParseError
from scrap_providers.providers.sportium.parser import parse_captured_events, resolve_sport

LINE = '<span data-testid="ta-infoTextHandicap">+1.5</span>'


def card(code: str, *prices: str, line: str = "") -> str:
    """Render one market card with a selection button per price."""
    buttons = "".join(
        f'<button data-testid="ta-SelectionButtonView-{index}">{line}'
        f'<span data-testid="ta-price_text">{price}</span></button>'
        for index, price in enumerate(prices)
    )
    return f'<div data-testid="ta-Market-1" class="ta-MarketType-{code}">{buttons}</div>'


def group(sport: str, *cards: str) -> str:
    """Render one captured group holding a single pre-match event."""
    names = "".join(
        f'<span data-testid="ta-ParticipantItem-participantName">{name}</span>'
        for name in ("Home", "Away")
    )
    return (
        f'<div data-sportium-group="" data-sportium-sport="{sport}" '
        'data-sportium-competition="League"><div data-testid="ta-EventListItem">'
        f'<span>26 dic, 13:30</span>{names}{"".join(cards)}</div></div>'
    )


def parse(*groups: str) -> list[tuple[str, str, str, str]]:
    """Parse captured groups into sport, market, selection, and odds."""
    quotes = parse_captured_events(
        "".join(groups),
        source_url="https://www.sportium.es/apuestas/deporte",
        captured_at=datetime(2026, 12, 25, tzinfo=timezone.utc),
    )
    return [(q.sport, q.market, q.selection, str(q.odds_decimal)) for q in quotes]


def markets(*groups: str) -> list[str]:
    """List the distinct markets parsed from captured groups, in order."""
    return list(dict.fromkeys(row[1] for row in parse(*groups)))


class SportiumScopeTests(unittest.TestCase):
    def test_both_results_of_one_match_are_kept(self):
        rows = parse(
            group("ice_hockey", card("HTOH", "1.60", "2.30"), card("MRES", "2.1", "4.2", "3.0"))
        )
        self.assertEqual(
            [
                ("ice_hockey", "1X2", "home", "2.1"),
                ("ice_hockey", "1X2", "draw", "4.2"),
                ("ice_hockey", "1X2", "away", "3.0"),
                ("ice_hockey", "moneyline", "home", "1.60"),
                ("ice_hockey", "moneyline", "away", "2.30"),
            ],
            rows,
        )

    def test_either_shape_is_accepted_alone(self):
        for sport in ("boxing", "rugby_union", "esports"):
            with self.subTest(sport=sport):
                self.assertEqual(["1X2"], markets(group(sport, card("MRES", "2", "9", "3"))))
                self.assertEqual(["moneyline"], markets(group(sport, card("HTOH", "2", "3"))))

    def test_each_market_is_emitted_once(self):
        rows = parse(group("basketball", card("HTOH", "1.5", "2.5"), card("H2HT", "1.6", "2.4")))
        self.assertEqual(["1.5", "2.5"], [row[3] for row in rows])

    def test_an_incomplete_market_does_not_hide_the_other(self):
        cards = card("MRES", "2.1", "-", "3.0"), card("HTOH", "1.6", "2.3")
        self.assertEqual(["moneyline"], markets(group("ice_hockey", *cards)))

    def test_two_way_card_is_not_the_result_of_a_three_way_sport(self):
        for slug in ("soccer", "futsal", "handball"):
            with self.subTest(slug=slug):
                cards = card("HTOH", "1.4", "2.8"), card("MRES", "2", "3", "4")
                self.assertEqual(["1X2"], markets(group(slug, *cards)))

    def test_lined_markets_are_rejected(self):
        cards = (
            card("FHOT", "1.9", "1.8"),
            card("HTOH", "1.9", "1.9", line=LINE),
            card("H2HT", "1.3", "3.4"),
        )
        rows = parse(group("basketball", *cards))
        self.assertEqual(["1.3", "3.4"], [row[3] for row in rows])

    def test_sports_out_of_scope_are_dropped(self):
        result = card("HTOH", "1.5", "2.5")
        for slug in ("cycling", "horse_racing", "greyhound_racing", "politics", ""):
            with self.subTest(slug=slug):
                self.assertEqual({"tennis"}, {r[0] for r in parse(group(slug, result), group("tennis", result))})
                with self.assertRaises(SportiumParseError):
                    parse(group(slug, result))

    def test_unmapped_route_slugs_keep_their_identifier(self):
        for slug in ("cricket", "rugby_league", "badminton", "beach_volleyball"):
            self.assertEqual(slug, resolve_sport(slug))


if __name__ == "__main__":
    unittest.main()
