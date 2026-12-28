"""Offline tests for the markets and sports Codere quotes are limited to."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from scrap_providers.providers.codere.errors import CodereParseError
from scrap_providers.providers.codere.parser import parse_captured_events, resolve_sport

RESULT_1X2 = (("1", "2,10"), ("X", "3,20"), ("2", "3,40"))
RESULT_2WAY = (("1", "1,75"), ("2", "2,05"))
TOTAL = (("Más 2,5", "1,90"), ("Menos 2,5", "1,90"))


def _row(*groups, sport="soccer", icon="", teams=("A", "B")) -> str:
    """Build one captured row in the markup the parser's selectors describe."""
    buttons = "".join(
        '<div class="game-buttons">'
        + "".join(
            f'<div class="result-button"><span class="sp-button-text-name">{label}</span>'
            f'<span class="current-odd">{price}</span></div>'
            for label, price in group
        )
        + "</div>"
        for group in groups
    )
    image = f'<img class="most-wanted-league__icon" src="/icon-{icon}-color.svg">' if icon else ""
    names = "".join(f"<p>{team}</p>" for team in teams)
    return (
        f'<div data-codere-group="" data-codere-sport="{sport}"><div class="game-row">'
        f'<p class="most-wanted-league">{image}Liga</p>'
        f'<p class="sp-text-color-date-time">Hoy 19:00</p>'
        f'<div class="participants">{names}</div>{buttons}</div></div>'
    )


def _parse(html: str):
    return parse_captured_events(
        html, source_url="https://example.test", captured_at=datetime(2026, 1, 1, tzinfo=timezone.utc)
    )


class CodereScopeTests(unittest.TestCase):
    def test_sports_out_of_scope_are_dropped(self):
        for handle in ("cine", "musica", "politica", "horse_racing", "cycling", "motorsport"):
            with self.subTest(handle=handle):
                html = _row(RESULT_1X2) + _row(RESULT_2WAY, sport=handle, teams=("C", "D"))
                self.assertEqual({"football"}, {quote.sport for quote in _parse(html)})
                with self.assertRaises(CodereParseError):
                    _parse(_row(RESULT_2WAY, sport=handle))

    def test_malformed_card_out_of_scope_does_not_fail_the_capture(self):
        html = _row(RESULT_1X2) + _row(RESULT_2WAY, sport="horse_racing", teams=("C",))
        self.assertEqual(3, len(_parse(html)))

    def test_unmapped_handle_uses_the_shared_identifier_format(self):
        self.assertEqual("rugby_league", resolve_sport("rugby-league"))
        self.assertEqual("water_polo", resolve_sport("Water Polo"))
        self.assertEqual("cricket", resolve_sport("cricket"))
        self.assertEqual("unknown", resolve_sport(""))

    def test_hyphenated_icon_outranks_the_page_sport(self):
        quotes = _parse(_row(RESULT_2WAY, icon="table-tennis"))
        self.assertEqual({"table_tennis"}, {quote.sport for quote in quotes})

    def test_only_result_groups_become_quotes(self):
        quotes = _parse(_row(TOTAL, RESULT_1X2))
        self.assertEqual({"1X2"}, {quote.market for quote in quotes})
        with self.assertRaises(CodereParseError):
            _parse(_row(TOTAL))

    def test_untitled_second_result_group_is_not_emitted(self):
        quotes = _parse(_row(RESULT_1X2, RESULT_2WAY))
        self.assertEqual({"1X2"}, {quote.market for quote in quotes})


if __name__ == "__main__":
    unittest.main()
