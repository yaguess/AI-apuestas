"""Offline tests for Winamax cards, whose class names change on every site update."""

from __future__ import annotations

import unittest

from bs4 import BeautifulSoup

from scrap_providers.providers.winamax import parser as winamax


def outcome(label: str, price: str) -> str:
    """Render one outcome button the way the site nests it."""
    return (
        '<div class="bet-group-outcome-odd"><div><div class="x1"></div>'
        f'<div class="x2">{label}</div>'
        f'<div class="x3"><span class="odd-button-value"><span>{price}</span></span></div>'
        "</div></div>"
    )


def card(kickoff: str, outcomes: list[tuple[str, str]]) -> BeautifulSoup:
    """Render one event card with made-up class names."""
    buttons = "".join(outcome(label, price) for label, price in outcomes)
    return BeautifulSoup(
        '<div data-testid="match-card-1"><div><span class="a">LaLiga</span><span>J12</span></div>'
        f"<div><div><p>Hull City</p></div><div>{kickoff}</div><div><p>Leeds</p></div></div>"
        f'<div class="bet-group-template">{buttons}</div></div>',
        "html.parser",
    ).div


THREE_WAY = [("Hull", "2,10"), ("Empate", "3,40"), ("Leeds", "3,05")]


class WinamaxCardTests(unittest.TestCase):
    def context(self, event):
        return winamax._event_context(
            event, sport="football", source_url="u", captured_at=None, raw_file="r"
        )

    def test_card_is_read_without_class_names(self):
        event = card("<i>Mañana</i><i>22:00</i>", THREE_WAY)
        context = self.context(event)
        self.assertEqual(("Hull City", "Leeds"), (context.home_team, context.away_team))
        self.assertEqual("LaLiga", context.competition)
        self.assertEqual(("Mañana", "22:00"), (context.date_label, context.event_time))
        market, _, prices = winamax._result_selections(event)
        self.assertEqual(("1X2", ["2.10", "3.40", "3.05"]), (market, [str(p) for p in prices]))

    def test_day_inside_or_missing_from_the_time(self):
        for kickoff, day in (("<i>Mañana, 22:00</i>", "Mañana"), ("<i>22:00</i>", None)):
            context = self.context(card(kickoff, THREE_WAY))
            self.assertEqual((day, "22:00"), (context.date_label, context.event_time))
            self.assertEqual("Hull City", context.home_team)

    def test_handicap_and_live_cards_are_left_out(self):
        handicap = card("<i>22:00</i>", [("Hull -3.5", "1,90"), ("Leeds +3.5", "1,90")])
        self.assertIsNone(winamax._result_selections(handicap))
        self.assertIsNone(self.context(card("<i>Descanso</i>", THREE_WAY)))


if __name__ == "__main__":
    unittest.main()
