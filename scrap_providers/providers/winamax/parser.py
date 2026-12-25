from __future__ import annotations

import csv
import json
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from scrap_providers.common_functions.constants import FORMAT_CSV, FORMAT_JSONL
from scrap_providers.common_functions.models import Quote
from scrap_providers.providers.winamax.errors import WinamaxParseError
from scrap_providers.providers.winamax.parser import (
    MARKET_1X2,
    MARKET_MONEYLINE,
    parse_captured_events,
    resolve_sport,
)
from scrap_providers.providers.winamax.scraper import (
    EXCLUDED_SPORT_IDS,
    MARK_CARDS_SCRIPT,
    SCROLL_SCRIPT,
    SPORT_IDS_SCRIPT,
    SPORT_LISTING_PATH_TEMPLATE,
)
from scrap_providers.providers.winamax.storage import append_quotes

# What: Captured Winamax HTML fixture path.
# Use case: Parser and storage tests exercise the same representative capture.
# Format: Workspace-relative Path derived from the test module.
FIXTURE = Path(__file__).parent / "fixtures" / "winamax_matches.html"

# What: Fixed UTC capture timestamp for tests.
# Use case: Storage layout assertions remain deterministic.
# Format: UTC datetime with microseconds omitted.
CAPTURED_AT = datetime(2026, 12, 23, 16, 39, 7, tzinfo=timezone.utc)

# What: Source URL recorded for fixture quotes.
# Use case: Identifies the page a quote without its own source came from.
# Format: Absolute Winamax sportsbook URL.
SOURCE_URL = "https://www.winamax.es/apuestas-deportivas"

# What: Markup of a capture whose only card is already in play.
# Use case: Proves a page with groups but no usable result market is rejected.
# Format: HTML fragment holding one marked in-play card wrapper.
IN_PLAY_ONLY_HTML = (
    '<div data-winamax-group="" data-winamax-sport="1">'
    '<div data-testid="match-card-78073186">'
    '<div data-testid="live-indicator" class="sc-jLgLzE cfFqzL"></div>'
    "</div></div>"
)


def parse(html: str | None = None) -> list[Quote]:
    """
    Parse the Winamax fixture.

    Parameters
    ----------
    html : str or None
        Markup to parse; the fixture file is read when omitted.

    Returns
    -------
    list[Quote]
        Normalized quotes extracted from the markup.
    """
    return parse_captured_events(
        html if html is not None else FIXTURE.read_text(encoding="utf-8"),
        source_url=SOURCE_URL,
        captured_at=CAPTURED_AT,
        raw_file="raw/winamax/fixture.html",
    )


def by_event(quotes: list[Quote], name: str) -> list[Quote]:
    """
    Select the quotes of one event.

    Parameters
    ----------
    quotes : list[Quote]
        Quotes to filter.
    name : str
        Event name to keep.

    Returns
    -------
    list[Quote]
        Quotes belonging to the named event, in capture order.
    """
    return [quote for quote in quotes if quote.event_name == name]


class WinamaxParserTests(unittest.TestCase):
    def test_extracts_only_complete_result_markets(self) -> None:
        """
        Keep only events whose result market is fully priced.
        """
        quotes = parse()
        # Alfa United 1X2 (3), Cedar Rovers 1X2 (3), and Halvorsen moneyline
        # (2). The in-play card, the dash-priced card, and the total-only card
        # contribute nothing.
        self.assertEqual(len(quotes), 8)
        self.assertEqual(
            {quote.event_name for quote in quotes},
            {
                "Alfa United v Bravo City FC",
                "Cedar Rovers v Delta Athletic",
                "Martin Halvorsen v Lars Bracken",
            },
        )

    def test_three_way_market_has_three_selections(self) -> None:
        """
        Read a three-way result as home, draw, and away.
        """
        quotes = by_event(parse(), "Alfa United v Bravo City FC")
        self.assertEqual([quote.market for quote in quotes], [MARKET_1X2] * 3)
        self.assertEqual([quote.selection for quote in quotes], ["home", "draw", "away"])
        self.assertEqual(
            [quote.selection_name for quote in quotes],
            ["Alfa United", "X", "Bravo City FC"],
        )
        self.assertEqual(
            [quote.odds_decimal for quote in quotes],
            [Decimal("2.90"), Decimal("3.70"), Decimal("2.20")],
        )

    def test_second_three_way_market_is_priced_independently(self) -> None:
        """
        Read every priced three-way card the capture holds.
        """
        quotes = by_event(parse(), "Cedar Rovers v Delta Athletic")
        self.assertEqual([quote.market for quote in quotes], [MARKET_1X2] * 3)
        self.assertEqual(
            [quote.odds_decimal for quote in quotes],
            [Decimal("7.00"), Decimal("3.65"), Decimal("1.50")],
        )

    def test_two_way_market_has_two_selections(self) -> None:
        """
        Read a two-way result as home and away.
        """
        quotes = by_event(parse(), "Martin Halvorsen v Lars Bracken")
        self.assertEqual([quote.market for quote in quotes], [MARKET_MONEYLINE] * 2)
        self.assertEqual([quote.selection for quote in quotes], ["home", "away"])
        self.assertEqual(
            [quote.selection_name for quote in quotes],
            ["Martin Halvorsen", "Lars Bracken"],
        )
        self.assertEqual(
            [quote.odds_decimal for quote in quotes],
            [Decimal("1.48"), Decimal("2.50")],
        )

    def test_sport_comes_from_the_capture_attribute(self) -> None:
        """
        Attribute every quote to the sport the capture recorded.
        """
        sports = {quote.event_name: quote.sport for quote in parse()}
        self.assertEqual(sports["Alfa United v Bravo City FC"], "football")
        self.assertEqual(sports["Cedar Rovers v Delta Athletic"], "football")
        self.assertEqual(sports["Martin Halvorsen v Lars Bracken"], "tennis")

    def test_competition_comes_from_the_card_header(self) -> None:
        """
        Read the competition the card header names.
        """
        quotes = parse()
        self.assertEqual(
            by_event(quotes, "Alfa United v Bravo City FC")[0].competition, "Supercopa"
        )
        self.assertEqual(
            by_event(quotes, "Cedar Rovers v Delta Athletic")[0].competition, "Premier League"
        )
        self.assertEqual(
            by_event(quotes, "Martin Halvorsen v Lars Bracken")[0].competition,
            "ITF Masculino - M15 Antalya",
        )

    def test_in_play_event_is_skipped(self) -> None:
        """
        Skip events that are already in play.
        """
        self.assertNotIn("Kilwa Town v Zanzibar FC", {quote.event_name for quote in parse()})

    def test_unpriced_market_is_skipped(self) -> None:
        """
        Skip a market the provider is not fully offering.
        """
        self.assertNotIn("Sable FC v Oasis SC", {quote.event_name for quote in parse()})

    def test_total_market_is_skipped(self) -> None:
        """
        Skip an event whose only market carries a line value.
        """
        self.assertNotIn("Yara Novak v Petra Lindqvist", {quote.event_name for quote in parse()})

    def test_handicap_market_is_skipped(self) -> None:
        """
        Skip an event whose only market carries a handicap line.
        """
        cases = {
            "half line": ("Halvorsen -24.5", "Bracken +24.5"),
            "whole line": ("Halvorsen -24", "Bracken +24"),
        }
        for name, (home, away) in cases.items():
            with self.subTest(name=name):
                html = FIXTURE.read_text(encoding="utf-8")
                html = html.replace(">M. Halvorsen<", f">{home}<").replace(">L. Bracken<", f">{away}<")
                quotes = parse(html)
                self.assertNotIn(
                    "Martin Halvorsen v Lars Bracken", {quote.event_name for quote in quotes}
                )

    def test_kickoff_time_is_read(self) -> None:
        """
        Read the local kickoff time a pre-match card prints.
        """
        quote = by_event(parse(), "Alfa United v Bravo City FC")[0]
        self.assertEqual(quote.event_time_local, "17:00")
        self.assertIsNone(quote.event_date_label)

    def test_day_label_is_split_from_the_time(self) -> None:
        """
        Split a kickoff label that carries a day from its time.
        """
        html = FIXTURE.read_text(encoding="utf-8").replace(">17:00<", ">26 dic, 13:30<")
        quote = by_event(parse(html), "Alfa United v Bravo City FC")[0]
        self.assertEqual(quote.event_date_label, "26 dic")
        self.assertEqual(quote.event_time_local, "13:30")

    def test_quote_metadata_is_normalized(self) -> None:
        """
        Record the provider, capture time, and source of every quote.
        """
        quote = parse()[0]
        self.assertEqual(quote.provider, "winamax")
        self.assertFalse(quote.in_play)
        self.assertEqual(quote.source_url, "https://www.winamax.es/apuestas-deportivas/sports/1")
        self.assertEqual(quote.captured_at, CAPTURED_AT)
        self.assertEqual(quote.raw_file, "raw/winamax/fixture.html")

    def test_rejects_page_without_captured_groups(self) -> None:
        """
        Reject a page that holds no captured event group.
        """
        with self.assertRaisesRegex(WinamaxParseError, "No result-market quotes"):
            parse_captured_events(
                "<html><body><div>Unavailable</div></body></html>",
                source_url=SOURCE_URL,
                captured_at=CAPTURED_AT,
            )

    def test_rejects_capture_with_only_in_play_events(self) -> None:
        """
        Reject a capture whose only event is already in play.
        """
        with self.assertRaisesRegex(WinamaxParseError, "No result-market quotes"):
            parse(IN_PLAY_ONLY_HTML)

    def test_rejects_event_without_two_participants(self) -> None:
        """
        Reject a card that does not name two participants.
        """
        html = FIXTURE.read_text(encoding="utf-8").replace(
            'class="sc-erIqft bbUGHa">Bravo City FC',
            'class="sc-erIqftOnly bbUGHa">Bravo City FC',
        )
        with self.assertRaisesRegex(WinamaxParseError, "Expected two participants"):
            parse(html)

    def test_rejects_event_with_an_empty_participant_name(self) -> None:
        """
        Reject a card whose participant name is blank.
        """
        html = FIXTURE.read_text(encoding="utf-8").replace(
            'class="sc-erIqft bbUGHa">Alfa United', 'class="sc-erIqft bbUGHa">'
        )
        with self.assertRaisesRegex(WinamaxParseError, "empty participant name"):
            parse(html)

    def test_duplicate_events_across_groups_are_deduplicated(self) -> None:
        """
        Drop an event repeated in another captured group.
        """
        html = FIXTURE.read_text(encoding="utf-8")
        start = html.index('<div data-winamax-group="" data-winamax-sport="5"')
        html = html.replace("</body>", html[start : html.index("</body>")] + "</body>")
        quotes = by_event(parse(html), "Martin Halvorsen v Lars Bracken")
        self.assertEqual(len(quotes), 2)


class WinamaxCaptureTests(unittest.TestCase):
    def test_discovery_script_reads_only_sport_routes(self) -> None:
        """
        Read sport ids from the navigation while dropping competition routes.
        """
        self.assertIn("/apuestas-deportivas/sports/", SPORT_IDS_SCRIPT)
        self.assertIn("Set", SPORT_IDS_SCRIPT)
        self.assertIn("/^\\d+$/", SPORT_IDS_SCRIPT)

    def test_excluded_route_ids_are_not_sports(self) -> None:
        """
        Keep the promotional hubs out of the walk by resolving them as hubs.
        """
        self.assertTrue(EXCLUDED_SPORT_IDS)
        for identifier in EXCLUDED_SPORT_IDS:
            with self.subTest(identifier=identifier):
                self.assertEqual(resolve_sport(identifier), identifier)

    def test_listing_path_interpolates_the_sport_id(self) -> None:
        """
        Build a listing route from a numeric sport id.
        """
        path = SPORT_LISTING_PATH_TEMPLATE.format(sport="2")
        self.assertEqual(path, "/apuestas-deportivas/sports/2")

    def test_scroll_script_steps_by_a_viewport_fraction(self) -> None:
        """
        Scroll the virtualized coupon by a fraction of the viewport.
        """
        self.assertIn("scrollBy", SCROLL_SCRIPT)
        self.assertIn("innerHeight", SCROLL_SCRIPT)

    def test_marking_script_records_the_capture_metadata(self) -> None:
        """
        Mark every cloned card with the sport and page it came from.
        """
        for key in ("meta.group", "meta.sportAttribute", "meta.sourceAttribute", "outerHTML"):
            with self.subTest(key=key):
                self.assertIn(key, MARK_CARDS_SCRIPT)


class WinamaxSportResolverTests(unittest.TestCase):
    def test_route_ids_resolve(self) -> None:
        """
        Map known route sport ids to stable sport identifiers.
        """
        cases = {
            "1": "football",
            "2": "basketball",
            "5": "tennis",
            "4": "ice_hockey",
            "15": "bandy",
            "20": "table_tennis",
            "21": "croquet",
            "117": "mma",
        }
        for identifier, expected in cases.items():
            with self.subTest(identifier=identifier):
                self.assertEqual(resolve_sport(identifier), expected)

    def test_spanish_names_resolve_regardless_of_accents(self) -> None:
        """
        Map accented Spanish sport names to stable sport identifiers.
        """
        cases = {
            "FÃºtbol": "football",
            "Tenis de mesa": "table_tennis",
            "Baloncesto": "basketball",
            "BÃ©isbol": "baseball",
            "Bandy": "bandy",
            "CrÃ³quet": "croquet",
        }
        for identifier, expected in cases.items():
            with self.subTest(identifier=identifier):
                self.assertEqual(resolve_sport(identifier), expected)

    def test_unknown_identifier_becomes_a_slug(self) -> None:
        """
        Turn an unknown identifier into a slug instead of a bare unknown.
        """
        self.assertEqual(resolve_sport("Kabaddi"), "kabaddi")

    def test_empty_identifier_is_unknown(self) -> None:
        """
        Report an empty route id as unknown.
        """
        self.assertEqual(resolve_sport(""), "unknown")


class WinamaxStorageTests(unittest.TestCase):
    def test_appends_jsonl_under_the_provider_tree(self) -> None:
        """
        Append quotes to a JSONL file under the provider directory.
        """
        quotes = parse()
        with TemporaryDirectory() as temp_dir:
            data_dir = Path(temp_dir)
            jsonl_path = append_quotes(data_dir, quotes, CAPTURED_AT, FORMAT_JSONL)
            append_quotes(data_dir, quotes[:1], CAPTURED_AT, FORMAT_JSONL)
            self.assertEqual(jsonl_path.parent.name, "winamax")
            lines = jsonl_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 9)
            self.assertEqual(json.loads(lines[0])["selection"], "home")

    def test_appends_csv_with_one_header(self) -> None:
        """
        Append quotes to a CSV file and write the header only once.
        """
        quotes = parse()
        with TemporaryDirectory() as temp_dir:
            csv_path = append_quotes(Path(temp_dir), quotes, CAPTURED_AT, FORMAT_CSV)
            append_quotes(Path(temp_dir), quotes[:1], CAPTURED_AT, FORMAT_CSV)
            with csv_path.open(encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 9)
            self.assertEqual(rows[0]["odds_decimal"], "2.90")


if __name__ == "__main__":
    unittest.main()

