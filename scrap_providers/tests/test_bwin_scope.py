"""Offline tests for the markets and sports the Bwin parser accepts."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from scrap_providers.providers.bwin.errors import BwinParseError
from scrap_providers.providers.bwin.parser import parse_captured_events, resolve_sport

TWO_WAY = ("1", "2")
THREE_WAY = ("1", "X", "2")


def group(sport: str, columns: list[tuple[str, ...]], titles: str = "") -> str:
    """Build a captured group holding one event priced in every column."""
    headers = "".join(
        "<ms-column-header>"
        + "".join(f'<span class="ch-header">{label}</span>' for label in labels)
        + "</ms-column-header>"
        for labels in columns
    )
    options = "".join(
        "<ms-option-group>"
        + f"<ms-option><ms-font-resizer>{index + 2}.5</ms-font-resizer></ms-option>" * len(labels)
        + "</ms-option-group>"
        for index, labels in enumerate(columns)
    )
    names = "".join(f'<div class="participant">{name}</div>' for name in ("A", "B"))
    return (
        f'<div data-bwin-group="" data-bwin-sport="{sport}" data-bwin-markets="{titles}">'
        f"{headers}<ms-event><ms-prematch-timer>Hoy / 19:00</ms-prematch-timer>"
        f'<div class="participant-container">{names}</div>{options}</ms-event></div>'
    )


def markets(html: str) -> list[tuple[str, str]]:
    """Return the market and price of every home quote, empty when none parse."""
    try:
        quotes = parse_captured_events(
            html, source_url="u", captured_at=datetime.now(timezone.utc)
        )
    except BwinParseError:
        return []
    return [(q.market, str(q.odds_decimal)) for q in quotes if q.selection == "home"]


class BwinMarketScopeTests(unittest.TestCase):
    def test_both_result_markets_of_one_match_are_emitted(self):
        columns = [THREE_WAY, TWO_WAY]
        expected = [("1X2", "2.5"), ("moneyline", "3.5")]
        self.assertEqual(expected, markets(group("boxeo-24", columns)))
        self.assertEqual(expected, markets(group("boxeo-24", columns, "Resultado|2 Way")))

    def test_derived_titles_are_refused(self):
        for title in ("1X2 1ª mitad", "Resultado 1er tiempo", "1X2 1er cuarto", "Resultado 1.er set"):
            self.assertEqual([], markets(group("fútbol-4", [THREE_WAY], title)), title)
        for title in ("Money Line - Mapa 1", "2 Way Hándicap"):
            self.assertEqual([], markets(group("esports-100", [TWO_WAY], title)), title)

    def test_regular_time_result_is_kept(self):
        html = group("fútbol-4", [THREE_WAY], "Resultado del partido (tiempo reglamentario)")
        self.assertEqual([("1X2", "2.5")], markets(html))

    def test_titled_match_winner_is_kept_beside_a_set_winner(self):
        html = group("tenis-5", [TWO_WAY, TWO_WAY], "2 Way|Ganador set 1")
        self.assertEqual([("moneyline", "2.5")], markets(html))

    def test_ambiguous_untitled_columns_are_refused(self):
        self.assertEqual([], markets(group("tenis-5", [TWO_WAY, TWO_WAY])))
        self.assertEqual([], markets(group("tenis-5", [TWO_WAY], "2 Way|Ganador set 1")))
        self.assertEqual([], markets(group("fútbol-4", [TWO_WAY])))

    def test_single_untitled_result_column_is_kept(self):
        self.assertEqual([("moneyline", "2.5")], markets(group("tenis-5", [TWO_WAY])))
        self.assertEqual([("1X2", "2.5")], markets(group("fútbol-4", [THREE_WAY])))


class BwinSportScopeTests(unittest.TestCase):
    def test_out_of_scope_sports_are_dropped(self):
        for route in ("ciclismo-10", "política-61", "deporte-nuevo-99", ""):
            self.assertEqual([], markets(group(route, [TWO_WAY])), route)
        mixed = group("nascar-1", [TWO_WAY]) + group("tenis-5", [TWO_WAY])
        self.assertEqual(1, len(markets(mixed)))

    def test_route_names_resolve_to_listed_identifiers(self):
        self.assertEqual("rugby_league", resolve_sport("rugby-league-31"))
        self.assertEqual("badminton", resolve_sport("bádminton-44"))
        self.assertEqual("water_polo", resolve_sport("water-polo-9"))
        self.assertEqual("unknown", resolve_sport(""))


if __name__ == "__main__":
    unittest.main()
