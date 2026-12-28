"""Offline tests for the markets and sports the Luckia parser lets through."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone

from scrap_providers.providers.luckia.errors import LuckiaParseError
from scrap_providers.providers.luckia.parser import (
    CATALOGUE_ATTRIBUTE,
    parse_captured_events,
    resolve_sport,
)

THREE_WAY = {"1": "2,20", "X": "3,45", "2": "3,25"}
TWO_WAY = {"1": "1,35", "2": "3,10"}


def _row(sport: str, groups: dict[str, dict[str, str]]) -> str:
    """Build one marked row pricing each bet type of ``groups``."""
    markets = "".join(
        f'<div class="lp-event__picks-group" data-bettypeid="{bet_type}">'
        + "".join(
            f'<div class="lp-event__pick" data-pick="{role}">'
            f'<span class="lp-event__pick-content">{price}</span></div>'
            for role, price in picks.items()
        )
        + "</div>"
        for bet_type, picks in groups.items()
    )
    return (
        f'<div data-luckia-group="" data-luckia-sport="{sport}">'
        '<span class="lp-event__extra-date">24 dic 12:00</span>'
        '<span class="lp-event__team-name-text">Home</span>'
        f'<span class="lp-event__team-name-text">Away</span>{markets}</div>'
    )


def _parse(catalogue: dict[str, str], *rows: str):
    """Parse a capture holding ``rows`` under one market catalogue."""
    payload = json.dumps(catalogue, ensure_ascii=False)
    html = f'<script type="application/json" {CATALOGUE_ATTRIBUTE}>{payload}</script>'
    return parse_captured_events(
        html + "".join(rows),
        source_url="https://www.luckia.es/apuestas/",
        captured_at=datetime(2026, 12, 28, tzinfo=timezone.utc),
    )


class LuckiaScopeTests(unittest.TestCase):
    def test_reads_the_accented_extra_time_winner_labels(self):
        # Escapes keep these labels right even if this file is re-encoded.
        for label in (
            "Ganador del partido (incl. pr\u00f3rroga)",
            "Ganador (incl. pr\u00f3rroga y penaltis)",
        ):
            with self.subTest(label=label):
                quotes = _parse({"7": label}, _row("baloncesto", {"7": TWO_WAY}))
                self.assertEqual(
                    [("basketball", "moneyline", "home"), ("basketball", "moneyline", "away")],
                    [(quote.sport, quote.market, quote.selection) for quote in quotes],
                )

    def test_emits_both_full_match_markets_of_one_event(self):
        catalogue = {"1": "1X2", "7": "Ganador (incl. pr\u00f3rroga y penaltis)"}
        quotes = _parse(catalogue, _row("hockey-hielo", {"1": THREE_WAY, "7": TWO_WAY}))
        self.assertEqual(
            ["1X2"] * 3 + ["moneyline"] * 2, [quote.market for quote in quotes]
        )

    def test_rejects_markets_that_are_not_the_full_match_result(self):
        for label, picks in (
            ("1X2 - 2UP (Pago anticipado)", THREE_WAY),
            ("1X2 - H\u00e1ndicap", THREE_WAY),
            ("1\u00aa mitad - 1X2", THREE_WAY),
            ("Ganador sin empate", TWO_WAY),
            ("Set 1 - Ganador", TWO_WAY),
        ):
            with self.subTest(label=label), self.assertRaises(LuckiaParseError):
                _parse({"9": label}, _row("futbol", {"9": picks}))

    def test_drops_sports_out_of_scope(self):
        rows = [
            _row(sport, {"3": TWO_WAY})
            for sport in ("ciclismo", "formula-1", "moto-gp", "kabaddi", "tenis")
        ]
        quotes = _parse({"3": "Ganador"}, *rows)
        self.assertEqual({"tennis"}, {quote.sport for quote in quotes})

    def test_hyphenated_slug_of_a_sport_in_scope_takes_its_identifier(self):
        self.assertEqual("rugby_league", resolve_sport("rugby-league"))
        self.assertEqual("cricket", resolve_sport("cricket"))
        self.assertEqual("table_tennis", resolve_sport("table_tennis"))
        self.assertEqual("kabaddi-sala", resolve_sport("Kabaddi-Sala"))


if __name__ == "__main__":
    unittest.main()
