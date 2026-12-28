"""Offline tests for the markets and sports the Winamax parser lets through."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from scrap_providers.providers.winamax import parser as winamax

THREE_WAY = [("Hull", "2,10"), ("Empate", "3,40"), ("Leeds", "3,05")]
TWO_WAY = [("Hull", "1,70"), ("Leeds", "2,10")]


def group(outcomes: list[tuple[str, str]]) -> str:
    """Render one market group the way the site nests it."""
    buttons = "".join(
        f'<div class="bet-group-outcome-odd"><div><div>{label}</div>'
        f'<div><span class="odd-button-value">{price}</span></div></div></div>'
        for label, price in outcomes
    )
    return f'<div class="bet-group-template">{buttons}</div>'


def capture(sport: str, *markets: list[tuple[str, str]]) -> str:
    """Render one captured match between Hull City and Leeds United."""
    return (
        f'<div data-winamax-group="" data-winamax-sport="{sport}">'
        '<div data-testid="match-card-1"><div><span>League</span></div>'
        "<div><p>Hull City</p><div><i>22:00</i></div><p>Leeds United</p></div>"
        f'{"".join(map(group, markets))}</div></div>'
    )


def parsed(html: str) -> list[tuple[str, str, str]]:
    """Parse a capture into sport, market, and selection."""
    quotes = winamax.parse_captured_events(
        html, source_url="u", captured_at=datetime.now(timezone.utc)
    )
    return [(quote.sport, quote.market, quote.selection) for quote in quotes]


class WinamaxScopeTests(unittest.TestCase):
    def test_shortened_names_are_the_match_winner(self):
        for label, name in (
            ("Halvorsen", "Martin Halvorsen"),
            ("M. Halvorsen", "Martin Halvorsen"),
            ("Man Utd", "Manchester United"),
            ("PSG", "Paris Saint-Germain"),
            ("LAFC", "Los Angeles FC"),
            ("Barça", "Barcelona"),
            ("Granollers/Zeballos", "Marcel Granollers / Horacio Zeballos"),
            ("Novak", "Dennis Novak"),
        ):
            with self.subTest(label=label):
                self.assertTrue(winamax._names_participant(label, name))

    def test_other_two_way_markets_are_left_out(self):
        names = ("Sinner Paris", "Novak Impar")
        for labels in (
            ["Sí", "No"],
            ["Par", "Impar"],
            ["1X", "X2"],
            ["Sinner o Empate", "Novak o Empate"],
            ["Novak", "Sinner"],
            ["Sinner", None],
        ):
            with self.subTest(labels=labels):
                self.assertIsNone(winamax._market_shape(labels, names))

    def test_card_with_both_markets_keeps_the_first_of_each(self):
        html = capture("4", [("Sí", "1,80"), ("No", "1,90")], THREE_WAY, TWO_WAY, THREE_WAY)
        self.assertEqual(
            [("1X2", "home"), ("1X2", "draw"), ("1X2", "away")]
            + [("moneyline", "home"), ("moneyline", "away")],
            [(market, selection) for _sport, market, selection in parsed(html)],
        )

    def test_two_way_football_is_not_the_match_result(self):
        self.assertEqual({"1X2"}, {row[1] for row in parsed(capture("1", TWO_WAY, THREE_WAY))})

    def test_sports_out_of_scope_are_left_out(self):
        html = "".join(capture(sport, TWO_WAY) for sport in ("17", "40", "48", "5", "9992"))
        self.assertEqual({"tennis", "rugby_league"}, {row[0] for row in parsed(html)})
        with self.assertRaises(winamax.WinamaxParseError):
            parsed(capture("17", TWO_WAY))


if __name__ == "__main__":
    unittest.main()
