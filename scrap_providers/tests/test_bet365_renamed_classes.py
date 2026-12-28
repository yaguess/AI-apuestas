"""Bet365 parsing must survive the site's regenerated CSS class names."""

from __future__ import annotations

import re
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from scrap_providers.common_functions.models import Quote
from scrap_providers.providers.bet365.parser import parse_homepage_markets

# What: Trimmed Bet365 capture from 2026-12-27, after its classes were renamed.
# Use case: Covers real nested markup, suspended events, and several dates per tab.
# Format: Workspace-relative Path derived from the test module.
FIXTURE = Path(__file__).parent / "fixtures" / "bet365_home_renamed_classes.html"


def parse(html: str) -> list[Quote]:
    return parse_homepage_markets(
        html,
        source_url="https://www.bet365.es/#/HO/",
        captured_at=datetime(2026, 12, 27, 17, 25, tzinfo=timezone.utc),
        raw_file="raw/bet365.html",
    )


class Bet365RenamedClassesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.html = FIXTURE.read_text(encoding="utf-8")
        self.quotes = parse(self.html)

    def odds(self, event_name: str) -> list[Decimal]:
        return [q.odds_decimal for q in self.quotes if q.event_name == event_name]

    def test_each_market_layout_is_read(self) -> None:
        self.assertEqual(
            self.odds("Crystal Palace v Arsenal"),
            [Decimal("8.00"), Decimal("5.25"), Decimal("1.36")],
        )
        self.assertEqual(self.odds("A Zverev v C Ruud"), [Decimal("1.22"), Decimal("4.33")])
        self.assertEqual(
            self.odds("OKC Thunder v HOU Rockets"), [Decimal("9.00"), Decimal("1.076")]
        )

    def test_class_names_are_irrelevant(self) -> None:
        without_classes = re.sub(r' class="[^"]*"', "", self.html)
        self.assertEqual(parse(without_classes), self.quotes)

    def test_suspended_event_is_skipped(self) -> None:
        self.assertEqual(self.odds("Manchester United v Nottingham Forest"), [])

    def test_each_event_takes_the_date_above_it(self) -> None:
        dates = {q.event_name: q.event_date_label for q in self.quotes}
        self.assertEqual(dates["OKC Thunder v HOU Rockets"], "Dom 27 dic")
        self.assertEqual(dates["CHA Hornets v MIA Heat"], "Lun 28 dic")

    def test_competition_tabs_resolve_to_their_sport(self) -> None:
        self.assertEqual(
            {q.competition: q.sport for q in self.quotes},
            {
                "Premier League": "football",
                "Six Kings Slam": "tennis",
                "NBA": "basketball",
                "NHL": "ice_hockey",
            },
        )


if __name__ == "__main__":
    unittest.main()
