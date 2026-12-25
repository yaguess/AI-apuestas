from __future__ import annotations

import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from scrap_providers.providers.bet365.parser import (
    MARKET_1X2,
    MARKET_MONEYLINE,
    parse_homepage_markets,
    resolve_sport,
)
from scrap_providers.common_functions.models import Quote

# What: Combined Bet365 multisport HTML fixture path.
# Use case: Parser tests cover multiple rendered sport tabs.
# Format: Workspace-relative Path derived from the test module.
FIXTURE = Path(__file__).parent / "fixtures" / "bet365_home_multisport.html"

# What: Fixed UTC capture timestamp for tests.
# Use case: Multisport parser assertions remain deterministic.
# Format: UTC datetime with microseconds omitted.
CAPTURED_AT = datetime(2026, 12, 17, 16, 21, 43, tzinfo=timezone.utc)

# What: Source URL recorded for fixture quotes.
# Use case: Identifies the homepage from which the fixture was captured.
# Format: Absolute Bet365 homepage URL.
SOURCE_URL = "https://www.bet365.es/#/HO/"


def parse(html: str | None = None) -> list[Quote]:
    return parse_homepage_markets(
        html if html is not None else FIXTURE.read_text(encoding="utf-8"),
        source_url=SOURCE_URL,
        captured_at=CAPTURED_AT,
        raw_file="raw/bet365/multisport.html",
    )


def by_event(quotes: list[Quote], name: str) -> list[Quote]:
    return [q for q in quotes if q.event_name == name]


class Bet365MarketTests(unittest.TestCase):
    def test_two_market_shapes_are_extracted(self) -> None:
        quotes = parse()
        # Fútbol 1X2 (1 event x 3) + La Liga 1X2 (1 x 3)
        # + Dardos two-way (1 x 2) + Euroliga grid moneyline (1 x 2).
        self.assertEqual(len(quotes), 10)
        self.assertEqual(
            {q.event_name for q in quotes},
            {
                "Real Avila v Real Madrid",
                "Sevilla v Racing Santander",
                "Bradley Brooks v Paul Krohne",
                "Real Madrid v Valencia",
            },
        )

    def test_1x2_market_has_three_selections(self) -> None:
        quotes = by_event(parse(), "Real Avila v Real Madrid")
        self.assertEqual([q.market for q in quotes], [MARKET_1X2] * 3)
        self.assertEqual([q.selection for q in quotes], ["home", "draw", "away"])
        self.assertEqual([q.selection_name for q in quotes], ["Real Avila", "X", "Real Madrid"])
        self.assertEqual(quotes[0].odds_decimal, Decimal("41.00"))

    def test_two_way_market_has_two_selections(self) -> None:
        quotes = by_event(parse(), "Bradley Brooks v Paul Krohne")
        self.assertEqual([q.market for q in quotes], [MARKET_MONEYLINE] * 2)
        self.assertEqual([q.selection for q in quotes], ["home", "away"])
        self.assertEqual([q.selection_name for q in quotes], ["Bradley Brooks", "Paul Krohne"])
        self.assertEqual([q.odds_decimal for q in quotes], [Decimal("1.44"), Decimal("2.75")])

    def test_grid_result_column_is_extracted(self) -> None:
        quotes = by_event(parse(), "Real Madrid v Valencia")
        self.assertEqual([q.market for q in quotes], [MARKET_MONEYLINE] * 2)
        self.assertEqual([q.selection for q in quotes], ["home", "away"])
        self.assertEqual([q.odds_decimal for q in quotes], [Decimal("1.35"), Decimal("3.10")])

    def test_sport_is_taken_from_the_tab(self) -> None:
        sports = {q.event_name: q.sport for q in parse()}
        self.assertEqual(sports["Real Avila v Real Madrid"], "football")
        self.assertEqual(sports["Bradley Brooks v Paul Krohne"], "darts")

    def test_rows_without_prices_are_skipped(self) -> None:
        self.assertNotIn(
            "Al Riyadh v Al-Ittihad Jeddah", {q.event_name for q in parse()}
        )

    def test_row_competition_overrides_pod_heading(self) -> None:
        real_avila = by_event(parse(), "Real Avila v Real Madrid")[0]
        self.assertEqual(real_avila.competition, "Copa del Rey")
        self.assertEqual(real_avila.event_time_local, "21:00")

    def test_unknown_tab_maps_to_unknown_sport(self) -> None:
        html = FIXTURE.read_text(encoding="utf-8").replace(
            'data-bet365-sport-tab="La Liga"', 'data-bet365-sport-tab="Deportes raros"'
        )
        sevilla = by_event(parse(html), "Sevilla v Racing Santander")[0]
        self.assertEqual(sevilla.sport, "deportes-raros")

    def test_duplicate_events_across_tabs_are_deduplicated(self) -> None:
        html = FIXTURE.read_text(encoding="utf-8")
        start = html.index('<div data-spotlight-pod="" data-bet365-sport-tab="La Liga">')
        html = html.replace("</body>", html[start:html.index("</body>")] + "</body>")
        sevilla = by_event(parse(html), "Sevilla v Racing Santander")
        self.assertEqual(len(sevilla), 3)
        self.assertEqual([q.selection for q in sevilla], ["home", "draw", "away"])

    def test_market_type_is_decided_by_header_not_by_markup(self) -> None:
        """Every market uses the same cpr-07 row; only the header differs."""
        html = FIXTURE.read_text(encoding="utf-8")
        # Turn the La Liga 1X2 header into an unsupported one.
        html = html.replace(
            '<span class="ccu-a42f35">1</span><span class="ccu-a42f35">X</span>'
            '<span class="ccu-a42f35">2</span>\n        </div>\n        <div class="cpr-07">\n'
            '          <div><span class="cpr-d7">Sevilla</span>',
            '<span class="ccu-a42f35">Ganará</span>'
            '<span class="ccu-a42f35">Total</span>\n        </div>\n        <div class="cpr-07">\n'
            '          <div><span class="cpr-d7">Sevilla</span>',
        )
        quotes = parse(html)
        self.assertNotIn("Sevilla v Racing Santander", {q.event_name for q in quotes})
        self.assertIn("Real Avila v Real Madrid", {q.event_name for q in quotes})


class Bet365SportResolverTests(unittest.TestCase):
    def test_exact_tab_names_resolve(self) -> None:
        cases = {
            "Fútbol": "football",
            "La Liga": "football",
            "Copa del Rey": "football",
            "Baloncesto": "basketball",
            "NBA": "basketball",
            "Tenis": "tennis",
            "Tenis de mesa": "table_tennis",
            "Dardos": "darts",
            "NFL": "american_football",
            "Fútbol australiano": "australian_football",
            "Boxeo": "boxing",
            "MMA": "mma",
            "Fight Night": "combat_sports",
            "Balonmano": "handball",
            "Voleibol": "volleyball",
            "Béisbol": "baseball",
            "Críquet": "cricket",
            "Golf": "golf",
            "Ciclismo": "cycling",
            "Fórmula 1": "formula_1",
            "Caballos": "horse_racing",
            "Galgos": "greyhound_racing",
            "eSports - Fútbol": "esports_football",
        }
        for tab, expected in cases.items():
            with self.subTest(tab=tab):
                self.assertEqual(resolve_sport(tab), expected)

    def test_renamed_competition_tabs_fall_back_to_keywords(self) -> None:
        cases = {
            "WTA Limoges": "tennis",
            "ATP Viena": "tennis",
            "Euroliga de baloncesto": "basketball",
            "Copa de fútbol sala": "futsal",
            "Liga de balonmano": "handball",
            "Torneo de dardos": "darts",
            "Carrera de caballos": "horse_racing",
        }
        for tab, expected in cases.items():
            with self.subTest(tab=tab):
                self.assertEqual(resolve_sport(tab), expected)

    def test_unknown_tab_becomes_a_slug_not_a_bare_unknown(self) -> None:
        self.assertEqual(resolve_sport("Deportes raros"), "deportes-raros")
        self.assertEqual(resolve_sport("Curling Mixto"), "curling-mixto")

    def test_empty_tab_defaults_to_football(self) -> None:
        self.assertEqual(resolve_sport(""), "football")


if __name__ == "__main__":
    unittest.main()
