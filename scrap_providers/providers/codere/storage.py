rom __future__ import annotations

import csv
import inspect
import json
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from bs4 import BeautifulSoup

from scrap_providers.auxiliar_functions.codere_cli import build_parser
from scrap_providers.providers.codere.errors import CodereParseError
from scrap_providers.providers.codere.parser import (
    COMPETITION_ATTRIBUTE,
    EVENT_SELECTOR,
    GROUP_ATTRIBUTE,
    MARKET_1X2,
    MARKET_MONEYLINE,
    parse_captured_events,
    resolve_sport,
)
from scrap_providers.providers.codere.scraper import (
    DEFAULT_SPORT_HANDLE,
    EXCLUDED_SECTION_LABELS,
    MARK_ROWS_SCRIPT,
    OUTRIGHTS_ROUTE_MARKER,
    ROW_SELECTOR,
    _entry,
    _is_outright,
    scrape_codere,
)
from scrap_providers.providers.codere.storage import append_quotes
from scrap_providers.common_functions.constants import FORMAT_CSV, FORMAT_JSONL
from scrap_providers.common_functions.models import Quote

# What: Captured Codere HTML fixture path.
# Use case: Parser and storage tests exercise the same representative capture.
# Format: Workspace-relative Path derived from the test module.
FIXTURE = Path(__file__).parent / "fixtures" / "codere_matches.html"

# What: Fixed UTC capture timestamp for tests.
# Use case: Storage layout assertions remain deterministic.
# Format: UTC datetime with microseconds omitted.
CAPTURED_AT = datetime(2026, 12, 23, 16, 46, 4, tzinfo=timezone.utc)

# What: Source URL recorded for fixture quotes.
# Use case: Identifies the page the fixture was captured from.
# Format: Absolute Codere sportsbook URL.
SOURCE_URL = "https://m.apuestas.codere.es/deportesEs/#/HomePage"


def parse(html: str | None = None) -> list[Quote]:
    """
    Parse the Codere fixture.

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
        raw_file="raw/codere/fixture.html",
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


class CodereParserTests(unittest.TestCase):
    def test_extracts_only_trustworthy_result_markets(self) -> None:
        """
        Keep only cards whose button group names a result.
        """
        quotes = parse()
        # Olympiacos 1X2 (3), Zalgiris moneyline (2), handball 1X2 (3). The
        # in-play card and the both-teams-to-score card contribute nothing.
        self.assertEqual(len(quotes), 8)
        self.assertEqual(
            {quote.event_name for quote in quotes},
            {
                "Olympiacos v AEK Athens",
                "BC \u017dalgiris v Valencia Basket",
                "BM Caserio Ciudad Real v Fertiberia Puerto Sagunto",
            },
        )

    def test_three_way_market_has_three_selections(self) -> None:
        """
        Read a three-way result as home, draw, and away.
        """
        quotes = by_event(parse(), "Olympiacos v AEK Athens")
        self.assertEqual([quote.market for quote in quotes], [MARKET_1X2] * 3)
        self.assertEqual([quote.selection for quote in quotes], ["home", "draw", "away"])
        self.assertEqual(
            [quote.selection_name for quote in quotes],
            ["Olympiacos", "X", "AEK Athens"],
        )
        self.assertEqual(
            [quote.odds_decimal for quote in quotes],
            [Decimal("1.75"), Decimal("3.50"), Decimal("4.10")],
        )

    def test_two_way_market_has_two_selections(self) -> None:
        """
        Read a two-way result as home and away.
        """
        quotes = by_event(parse(), "BC \u017dalgiris v Valencia Basket")
        self.assertEqual([quote.market for quote in quotes], [MARKET_MONEYLINE] * 2)
        self.assertEqual([quote.selection for quote in quotes], ["home", "away"])
        self.assertEqual(
            [quote.selection_name for quote in quotes],
            ["BC \u017dalgiris", "Valencia Basket"],
        )
        self.assertEqual(
            [quote.odds_decimal for quote in quotes],
            [Decimal("1.80"), Decimal("2")],
        )

    def test_sport_comes_from_the_card_icon(self) -> None:
        """
        Attribute every quote to the sport the card's icon names.
        """
        sports = {quote.event_name: quote.sport for quote in parse()}
        self.assertEqual(sports["Olympiacos v AEK Athens"], "football")
        self.assertEqual(sports["BC \u017dalgiris v Valencia Basket"], "basketball")
        self.assertEqual(
            sports["BM Caserio Ciudad Real v Fertiberia Puerto Sagunto"], "handball"
        )

    def test_competition_comes_from_the_card_label(self) -> None:
        """
        Read the competition the card names beside its icon.
        """
        quotes = by_event(parse(), "Olympiacos v AEK Athens")
        self.assertEqual({quote.competition for quote in quotes}, {"Grecia Super League"})

    def test_competition_falls_back_to_the_capture(self) -> None:
        """
        Use the capture competition when the card names none.
        """
        html = FIXTURE.read_text(encoding="utf-8")
        html = html.replace(
            f'{COMPETITION_ATTRIBUTE}="Liga Asobal"',
            f'{COMPETITION_ATTRIBUTE}="Liga Asobal (capturada)"',
        )
        html = html.replace("/>Liga Asobal</p>", "/></p>")
        quotes = by_event(
            parse(html), "BM Caserio Ciudad Real v Fertiberia Puerto Sagunto"
        )
        self.assertEqual({quote.competition for quote in quotes}, {"Liga Asobal (capturada)"})

    def test_sport_falls_back_to_the_capture(self) -> None:
        """
        Use the capture sport when the card's icon names none.
        """
        html = FIXTURE.read_text(encoding="utf-8").replace("icon-basketball-color.svg", "")
        quotes = by_event(parse(html), "BC \u017dalgiris v Valencia Basket")
        self.assertEqual({quote.sport for quote in quotes}, {"football"})

    def test_in_play_event_is_skipped(self) -> None:
        """
        Skip events that are already in play.
        """
        self.assertNotIn(
            "Al Ahli Saudi FC v AL Nassr FC", {quote.event_name for quote in parse()}
        )

    def test_non_result_market_is_skipped(self) -> None:
        """
        Skip a card whose exposed market is not a result.
        """
        self.assertNotIn("Tondela v Benfica B", {quote.event_name for quote in parse()})

    def test_incomplete_market_is_skipped(self) -> None:
        """
        Skip a market the provider is not fully offering.
        """
        html = FIXTURE.read_text(encoding="utf-8").replace(
            '<span class="current-odd">4,10</span>', '<span class="current-odd"></span>'
        )
        self.assertNotIn("Olympiacos v AEK Athens", {quote.event_name for quote in parse(html)})

    def test_date_label_and_time_are_split(self) -> None:
        """
        Split the kickoff label into a date label and a local time.
        """
        quote = parse()[0]
        self.assertEqual(quote.event_date_label, "Hoy")
        self.assertEqual(quote.event_time_local, "19:00")

    def test_quote_metadata_is_normalized(self) -> None:
        """
        Record the provider, capture time, and source of every quote.
        """
        quote = parse()[0]
        self.assertEqual(quote.provider, "codere")
        self.assertFalse(quote.in_play)
        self.assertEqual(quote.source_url, SOURCE_URL)
        self.assertEqual(quote.captured_at, CAPTURED_AT)
        self.assertEqual(quote.raw_file, "raw/codere/fixture.html")

    def test_rejects_page_without_captured_groups(self) -> None:
        """
        Reject a page that holds no captured event group.
        """
        with self.assertRaisesRegex(CodereParseError, "No result-market quotes"):
            parse_captured_events(
                "<html><body><div>Unavailable</div></body></html>",
                source_url=SOURCE_URL,
                captured_at=CAPTURED_AT,
            )

    def test_rejects_event_without_two_participants(self) -> None:
        """
        Reject a card that does not name two participants.
        """
        html = FIXTURE.read_text(encoding="utf-8").replace(
            '<p class="sp-text-title sp-text-color-base sp-text-ellipsis m-0">AEK Athens</p>',
            "",
        )
        with self.assertRaisesRegex(CodereParseError, "Expected two participants"):
            parse(html)

    def test_rejects_event_with_an_empty_participant_name(self) -> None:
        """
        Reject a card whose participant name is blank.
        """
        html = FIXTURE.read_text(encoding="utf-8").replace(">AEK Athens</p>", "></p>")
        with self.assertRaisesRegex(CodereParseError, "empty participant name"):
            parse(html)

    def test_duplicate_events_across_groups_are_deduplicated(self) -> None:
        """
        Drop an event repeated in another captured group.
        """
        html = FIXTURE.read_text(encoding="utf-8")
        start = html.index(f'<div {GROUP_ATTRIBUTE}="" data-codere-sport="soccer"')
        start = html.index(f'{COMPETITION_ATTRIBUTE}="Euroliga"', start)
        start = html.rindex("<div ", 0, start)
        html = html.replace("</body>", html[start : html.index("</body>")] + "</body>")
        quotes = by_event(parse(html), "BC \u017dalgiris v Valencia Basket")
        self.assertEqual(len(quotes), 2)

    def test_one_group_holding_several_rows_is_fully_read(self) -> None:
        """
        Read every event a competition page renders inside one captured group.
        """
        soup = BeautifulSoup(FIXTURE.read_text(encoding="utf-8"), "html.parser")
        wrappers = soup.select(f"[{GROUP_ATTRIBUTE}]")
        first, second = wrappers[1], wrappers[2]
        first.append(second.select_one(EVENT_SELECTOR))
        second.decompose()
        quotes = parse(str(soup))
        self.assertIn("Olympiacos v AEK Athens", {quote.event_name for quote in quotes})
        self.assertIn(
            "BC \u017dalgiris v Valencia Basket", {quote.event_name for quote in quotes}
        )

    def test_group_without_rows_yields_no_quote(self) -> None:
        """
        Ignore a captured group that holds no event row.
        """
        soup = BeautifulSoup(FIXTURE.read_text(encoding="utf-8"), "html.parser")
        wrapper = soup.select_one(f'[{COMPETITION_ATTRIBUTE}="Grecia Super League"]')
        for node in wrapper.select(EVENT_SELECTOR):
            node.decompose()
        quotes = parse(str(soup))
        self.assertNotIn("Olympiacos v AEK Athens", {quote.event_name for quote in quotes})


class CodereCaptureTests(unittest.TestCase):
    def test_capture_script_marks_every_wrapper_attribute(self) -> None:
        """
        Mark each captured row with the four attributes the parser resolves.
        """
        for key in (
            "meta.group",
            "meta.sportAttribute",
            "meta.sourceAttribute",
            "meta.competitionAttribute",
        ):
            with self.subTest(key=key):
                self.assertIn(key, MARK_ROWS_SCRIPT)

    def test_capture_and_parser_agree_on_the_event_element(self) -> None:
        """
        Select the same event element when capturing and when parsing.
        """
        self.assertEqual(ROW_SELECTOR, EVENT_SELECTOR)

    def test_capture_marks_every_row_of_a_page(self) -> None:
        """
        Wrap each rendered row of a page, not only the first one.
        """
        self.assertIn("nodes.map", MARK_ROWS_SCRIPT)
        self.assertIn("cloneNode", MARK_ROWS_SCRIPT)

    def test_capture_marks_each_row_with_the_sport_of_its_own_icon(self) -> None:
        """
        Derive the sport of a row from the icon the row itself carries.
        """
        self.assertIn("icon-([a-z0-9_-]+)-color", MARK_ROWS_SCRIPT)
        self.assertIn("handle || meta.sport", MARK_ROWS_SCRIPT)


class CodereWalkTests(unittest.TestCase):
    def test_scrape_codere_exposes_the_all_sports_switch(self) -> None:
        """
        Default the capture to the wide walk and keep the narrow one opt-in.
        """
        signature = inspect.signature(scrape_codere)
        self.assertTrue(signature.parameters["all_sports"].default)

    def test_cli_defaults_to_the_wide_walk(self) -> None:
        """
        Default the command line to every sport, with an opt-in narrow flag.
        """
        args = build_parser().parse_args([])
        self.assertFalse(args.homepage_only)

    def test_cli_homepage_only_switches_to_the_narrow_walk(self) -> None:
        """
        Request the landing coupon only when the narrow flag is given.
        """
        args = build_parser().parse_args(["--homepage-only"])
        self.assertTrue(args.homepage_only)

    def test_live_and_outright_sections_are_not_walked(self) -> None:
        """
        Leave out sidebar sections that hold no pre-match result coupon.
        """
        self.assertIn("Ahora en directo", EXCLUDED_SECTION_LABELS)
        self.assertIn("Codere Survivor", EXCLUDED_SECTION_LABELS)

    def test_today_section_is_a_prematch_surface(self) -> None:
        """
        Walk the today section, which lists same-day pre-match fixtures.
        """
        self.assertNotIn("Hoy", EXCLUDED_SECTION_LABELS)

    def test_outright_competitions_are_recognised(self) -> None:
        """
        Recognise the outright label the client renders for tournament markets.
        """
        self.assertTrue(_is_outright("Anticipadas - Australian Open"))
        self.assertFalse(_is_outright("Premier League"))

    def test_outright_route_is_not_waited_out(self) -> None:
        """
        Name the route a competition without a head-to-head coupon lands on.
        """
        self.assertEqual(OUTRIGHTS_ROUTE_MARKER, "MercadosPage")

    def test_entry_prefers_the_menu_sport_over_the_icon(self) -> None:
        """
        Attribute an entry to the sport the site's own menu reports.
        """
        found = {"label": "Tenis", "markup": "icon-basketball-color.svg"}
        self.assertEqual(_entry(found, {"Tenis": "tennis"})[2], "tennis")

    def test_entry_falls_back_to_the_icon_handle(self) -> None:
        """
        Attribute an entry the menu omits to the sport its icon names.
        """
        found = {"label": "Baloncesto", "markup": "icon-basketball-color.svg"}
        self.assertEqual(_entry(found, {})[2], "basketball")

    def test_entry_without_any_sport_signal_uses_the_landing_default(self) -> None:
        """
        Record the landing sport when an entry names none at all.
        """
        found = {"label": "Promociones", "markup": "<ion-item></ion-item>"}
        self.assertEqual(_entry(found, {})[2], DEFAULT_SPORT_HANDLE)


class CodereSportResolverTests(unittest.TestCase):
    def test_exact_handles_resolve(self) -> None:
        """
        Map known provider handles to stable sport identifiers.
        """
        cases = {
            "soccer": "football",
            "basketball": "basketball",
            "handball": "handball",
            "artes_marciales": "mma",
            "boxeo": "boxing",
            "rugby": "rugby_union",
        }
        for handle, expected in cases.items():
            with self.subTest(handle=handle):
                self.assertEqual(resolve_sport(handle), expected)

    def test_unknown_handle_becomes_a_slug(self) -> None:
        """
        Turn an unknown handle into a slug instead of a bare unknown.
        """
        self.assertEqual(resolve_sport("Kabaddi"), "kabaddi")

    def test_empty_handle_is_unknown(self) -> None:
        """
        Report an empty provider handle as unknown.
        """
        self.assertEqual(resolve_sport(""), "unknown")


class CodereStorageTests(unittest.TestCase):
    def test_appends_jsonl_under_the_provider_tree(self) -> None:
        """
        Append quotes to a JSONL file under the provider directory.
        """
        quotes = parse()
        with TemporaryDirectory() as temp_dir:
            data_dir = Path(temp_dir)
            jsonl_path = append_quotes(data_dir, quotes, CAPTURED_AT, FORMAT_JSONL)
            append_quotes(data_dir, quotes[:1], CAPTURED_AT, FORMAT_JSONL)
            self.assertEqual(jsonl_path.parent.name, "codere")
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
            self.assertEqual(rows[0]["odds_decimal"], "1.75")


if __name__ == "__main__":
    unittest.main()

