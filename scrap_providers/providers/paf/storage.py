from __future__ import annotations

import csv
import io
import json
import sys
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from scrap_providers.common_functions.console import configure_console
from scrap_providers.common_functions.constants import FORMAT_CSV, FORMAT_JSONL
from scrap_providers.common_functions.models import Quote
from scrap_providers.paf.errors import PafParseError
from scrap_providers.paf.parser import (
    AWAY_OUTCOME_TYPE,
    DRAW_OUTCOME_TYPE,
    HOME_OUTCOME_TYPE,
    MARKET_1X2,
    MARKET_MONEYLINE,
    PRE_MATCH_STATE,
    RESULT_OFFER_TYPE_ID,
    parse_captured_events,
    resolve_sport,
)
from scrap_providers.paf.scraper import (
    DEFAULT_URL,
    LISTING_FILE_NAME,
    SPORT_LINK_PATTERN,
    _is_listing,
)
from scrap_providers.paf.storage import append_quotes

# What: Captured PAF JSON fixture path.
# Use case: Parser and storage tests exercise the same representative capture.
# Format: Workspace-relative Path derived from the test module.
FIXTURE = Path(__file__).parent / "fixtures" / "paf_matches.json"

# What: Fixed UTC capture timestamp for tests.
# Use case: Storage layout and kickoff label assertions remain deterministic.
# Format: UTC datetime with microseconds omitted.
CAPTURED_AT = datetime(2026, 12, 24, 9, 18, 52, tzinfo=timezone.utc)

# What: Source URL recorded for fixture quotes.
# Use case: Identifies the sportsbook entry the fixture was captured from.
# Format: Absolute PAF sportsbook URL.
SOURCE_URL = "https://www.paf.es/apuestas"

# What: Sport hub the synthetic payloads are filed under.
# Use case: Keeps the hand-built captures shaped like the provider's own.
# Format: Lowercase provider sport slug.
FIXTURE_HUB = "football"


def parse(payload: str | None = None) -> list[Quote]:
    """
    Parse the PAF fixture.

    Parameters
    ----------
    payload : str or None
        Capture text to parse; the fixture file is read when omitted.

    Returns
    -------
    list[Quote]
        Normalized quotes extracted from the capture.
    """
    return parse_captured_events(
        payload if payload is not None else FIXTURE.read_text(encoding="utf-8"),
        source_url=SOURCE_URL,
        captured_at=CAPTURED_AT,
        raw_file="raw/paf/fixture.json",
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


def outcome(
    *,
    type_name: str,
    label: str,
    odds: int | None,
    status: str = "OPEN",
    line: int | None = None,
    outcome_id: int = 1,
) -> dict:
    """
    Build one outcome document shaped like the provider's own payload.

    Parameters
    ----------
    type_name : str
        Provider outcome type, such as ``OT_ONE``.
    label : str
        Outcome label the provider renders.
    odds : int or None
        Published odds in thousandths, or None for an unpriced outcome.
    status : str
        Provider outcome status.
    line : int or None
        Handicap line in thousandths; omitted when the outcome has none.
    outcome_id : int
        Provider outcome identifier.

    Returns
    -------
    dict
        Outcome document.
    """
    document: dict = {"id": outcome_id, "label": label, "type": type_name, "odds": odds, "status": status}
    if line is not None:
        document["line"] = line
    return document


def offer(
    *,
    outcomes: list[dict],
    offer_type_id: int = RESULT_OFFER_TYPE_ID,
    label: str = "Resultado Final",
    name: str = "Partido",
) -> dict:
    """
    Build one market document shaped like the provider's own payload.

    Parameters
    ----------
    outcomes : list[dict]
        Outcomes of the market, in provider order.
    offer_type_id : int
        Provider offer type identifier.
    label : str
        Translated criterion label.
    name : str
        Translated offer type name.

    Returns
    -------
    dict
        Market document.
    """
    return {
        "id": 1,
        "criterion": {"id": 1, "label": label, "englishLabel": "Full Time", "lifetime": "FULL_TIME"},
        "betOfferType": {"id": offer_type_id, "name": name, "englishName": name},
        "outcomes": outcomes,
    }


def entry(
    *,
    offers: list[dict],
    state: str = PRE_MATCH_STATE,
    home_name: str = "Home Side",
    away_name: str = "Away Side",
    path_key: str = "football",
    event_id: int = 1,
) -> dict:
    """
    Build one captured listing entry shaped like the provider's own payload.

    Parameters
    ----------
    offers : list[dict]
        Markets the event publishes.
    state : str
        Provider event state.
    home_name : str
        Home participant name.
    away_name : str
        Away participant name.
    path_key : str
        Breadcrumb key naming the sport.
    event_id : int
        Provider event identifier.

    Returns
    -------
    dict
        Listing entry holding one event and its markets.
    """
    return {
        "event": {
            "id": event_id,
            "name": f"{home_name} - {away_name}",
            "homeName": home_name,
            "awayName": away_name,
            "start": "2026-12-24T10:00:00Z",
            "group": "Liga",
            "path": [
                {"id": 1, "name": "Fútbol", "englishName": "Football", "termKey": path_key},
                {"id": 2, "name": "España", "englishName": "Spain", "termKey": "spain"},
                {"id": 3, "name": "Liga", "englishName": "League", "termKey": "liga"},
            ],
            "sport": "FOOTBALL",
            "state": state,
        },
        "betOffers": offers,
    }


def payload_with(entries: list[dict], hub: str = FIXTURE_HUB) -> str:
    """
    Build a minimal capture holding the given listing entries.

    Parameters
    ----------
    entries : list[dict]
        Listing entries to place in the capture.
    hub : str
        Provider sport hub the entries are filed under.

    Returns
    -------
    str
        JSON capture text accepted by the parser.
    """
    return json.dumps({"sports": {hub: list(entries)}}, ensure_ascii=False)


def three_way_offer() -> dict:
    """
    Build a fully priced three-way result offer of the synthetic event.

    Returns
    -------
    dict
        Result market offering 1, X, and 2.
    """
    return offer(
        outcomes=[
            outcome(type_name=HOME_OUTCOME_TYPE, label="1", odds=2250),
            outcome(type_name=DRAW_OUTCOME_TYPE, label="X", odds=2900),
            outcome(type_name=AWAY_OUTCOME_TYPE, label="2", odds=3400),
        ]
    )


class PafParserTests(unittest.TestCase):
    def test_extracts_one_quote_per_priced_outcome(self) -> None:
        """
        Read one quote per outcome of each fully priced pre-match result.
        """
        quotes = parse()
        self.assertEqual(len(quotes), 21)
        self.assertEqual(len({(q.sport, q.event_name) for q in quotes}), 9)

    def test_three_way_market_has_three_selections(self) -> None:
        """
        Read a three-way result as home, draw, and away.
        """
        quotes = by_event(parse(), "Baku Sporting v Cəbrayıl FK")
        self.assertEqual([q.market for q in quotes], [MARKET_1X2] * 3)
        self.assertEqual([q.selection for q in quotes], ["home", "draw", "away"])
        self.assertEqual([q.selection_name for q in quotes], ["1", "X", "2"])
        self.assertEqual(
            [q.odds_decimal for q in quotes],
            [Decimal("6.4"), Decimal("4.7"), Decimal("1.43")],
        )

    def test_two_way_market_has_two_selections(self) -> None:
        """
        Read a two-way result as home and away.
        """
        quotes = by_event(parse(), "Busan KCC Egis v Wonju Dongbu Promy")
        self.assertEqual([q.market for q in quotes], [MARKET_MONEYLINE] * 2)
        self.assertEqual([q.selection for q in quotes], ["home", "away"])
        self.assertEqual(
            [q.selection_name for q in quotes],
            ["Busan KCC Egis", "Wonju Dongbu Promy"],
        )
        self.assertEqual(
            [q.odds_decimal for q in quotes],
            [Decimal("2.04"), Decimal("1.68")],
        )

    def test_reversed_outcome_order_is_normalized(self) -> None:
        """
        Order the sides by outcome type, not by their position in the payload.

        The darts match publishes its away outcome first, so a positional read
        would swap the two prices.
        """
        quotes = by_event(parse(), "Adam Gawlas v Jermaine Wattimena")
        self.assertEqual([q.selection for q in quotes], ["home", "away"])
        self.assertEqual(
            [q.selection_name for q in quotes],
            ["Adam Gawlas", "Jermaine Wattimena"],
        )
        self.assertEqual(
            [q.odds_decimal for q in quotes],
            [Decimal("3.5"), Decimal("1.3")],
        )

    def test_spanish_draw_label_is_recognized(self) -> None:
        """
        Accept a three-way result whose draw is labelled ``Empate``.
        """
        quotes = by_event(parse(), "Växjö IBK v Storvreta IBK")
        self.assertEqual([q.selection for q in quotes], ["home", "draw", "away"])
        self.assertEqual([q.selection_name for q in quotes], ["Växjö IBK", "X", "Storvreta IBK"])
        self.assertEqual(quotes[1].odds_decimal, Decimal("6"))

    def test_in_play_event_is_skipped(self) -> None:
        """
        Skip an event that has already kicked off.
        """
        names = {quote.event_name for quote in parse()}
        self.assertNotIn("Pusamania Borneo v Arema", names)

    def test_suspended_outcome_skips_the_whole_market(self) -> None:
        """
        Skip a result market whose home outcome is suspended.
        """
        names = {quote.event_name for quote in parse()}
        self.assertNotIn("Beşiktaş v Eskişehirspor", names)

    def test_event_without_markets_is_skipped(self) -> None:
        """
        Skip an event that publishes no market at all.
        """
        names = {quote.event_name for quote in parse()}
        self.assertNotIn("Nueva Zelanda (Yoru) v Ucrania (shatik666)", names)

    def test_sport_follows_the_breadcrumb(self) -> None:
        """
        Attribute every quote to the sport its breadcrumb names.
        """
        sports = {q.event_name: q.sport for q in parse()}
        self.assertEqual(sports["Baku Sporting v Cəbrayıl FK"], "football")
        self.assertEqual(sports["Landshut Cannibals v Star Bulls Rosenheim"], "ice_hockey")
        self.assertEqual(sports["Phoenix Suns (OldJhin) v Detroit Pistons (Lalkoff)"], "esports")

    def test_competition_omits_the_sport_breadcrumb(self) -> None:
        """
        Build the competition from the breadcrumb below the sport level.
        """
        quote = by_event(parse(), "Baku Sporting v Cəbrayıl FK")[0]
        self.assertEqual(quote.competition, "Azerbaiyán - 1ª División")

    def test_kickoff_is_rendered_in_provider_local_time(self) -> None:
        """
        Render the UTC kickoff in the provider's own market timezone.
        """
        # 2026-12-24T10:00:00Z is 11:00 in Europe/Madrid.
        quote = by_event(parse(), "Baku Sporting v Cəbrayıl FK")[0]
        self.assertEqual(quote.event_date_label, "Jue 24 dic")
        self.assertEqual(quote.event_time_local, "11:00")

    def test_quote_metadata_is_normalized(self) -> None:
        """
        Record the provider, capture time, and source of every quote.
        """
        quote = parse()[0]
        self.assertEqual(quote.provider, "paf")
        self.assertFalse(quote.in_play)
        self.assertEqual(quote.source_url, SOURCE_URL)
        self.assertEqual(quote.captured_at, CAPTURED_AT)
        self.assertEqual(quote.raw_file, "raw/paf/fixture.json")

    def test_handicap_is_not_a_result(self) -> None:
        """
        Reject a two-way market whose outcomes carry a line.
        """
        payload = payload_with([entry(
                offers=[
                    offer(
                        label="Hándicap",
                        name="Handicap",
                        outcomes=[
                            outcome(type_name=HOME_OUTCOME_TYPE, label="Home Side", odds=1900, line=-1000),
                            outcome(type_name=AWAY_OUTCOME_TYPE, label="Away Side", odds=1900, line=1000),
                        ],
                    )
                ]
            )
        ])
        with self.assertRaisesRegex(PafParseError, "No result-market quotes"):
            parse(payload)

    def test_first_goal_market_is_not_a_result(self) -> None:
        """
        Reject a three-way market whose middle outcome is not a draw.
        """
        payload = payload_with([entry(
                offers=[
                    offer(
                        label="Equipo que marca el 1º gol",
                        outcomes=[
                            outcome(type_name=HOME_OUTCOME_TYPE, label="Home Side", odds=2600),
                            outcome(type_name=DRAW_OUTCOME_TYPE, label="Sin Gol", odds=2500),
                            outcome(type_name=AWAY_OUTCOME_TYPE, label="Away Side", odds=3400),
                        ],
                    ),
                    three_way_offer(),
                ]
            )
        ])
        quotes = parse(payload)
        self.assertEqual([q.selection for q in quotes], ["home", "draw", "away"])
        self.assertEqual(
            [q.odds_decimal for q in quotes],
            [Decimal("2.25"), Decimal("2.9"), Decimal("3.4")],
        )

    def test_extra_outcome_is_not_a_result(self) -> None:
        """
        Reject a market that prices four outcomes.
        """
        payload = payload_with([entry(
                offers=[
                    offer(
                        label="Sin empate",
                        outcomes=[
                            outcome(type_name=HOME_OUTCOME_TYPE, label="Home Side", odds=1800),
                            outcome(type_name=DRAW_OUTCOME_TYPE, label="No empate", odds=1900),
                            outcome(type_name=AWAY_OUTCOME_TYPE, label="Away Side", odds=2000),
                            outcome(type_name="OT_FOUR", label="Otro", odds=2100),
                        ],
                    )
                ]
            )
        ])
        with self.assertRaisesRegex(PafParseError, "No result-market quotes"):
            parse(payload)

    def test_unpriced_market_is_skipped(self) -> None:
        """
        Skip a market whose outcomes are not all priced.
        """
        market = three_way_offer()
        market["outcomes"][1]["odds"] = None
        with self.assertRaisesRegex(PafParseError, "No result-market quotes"):
            parse(payload_with([entry(offers=[market])]))

    def test_draw_is_not_accepted_on_a_two_way_market(self) -> None:
        """
        Reject a two-outcome market that still carries a draw label.
        """
        payload = payload_with([entry(
                offers=[
                    offer(
                        label="Doble oportunidad",
                        outcomes=[
                            outcome(type_name=HOME_OUTCOME_TYPE, label="Home Side", odds=1200),
                            outcome(type_name=AWAY_OUTCOME_TYPE, label="X", odds=1300),
                        ],
                    )
                ]
            )
        ])
        with self.assertRaisesRegex(PafParseError, "No result-market quotes"):
            parse(payload)

    def test_event_without_result_market_is_skipped(self) -> None:
        """
        Skip an event that only publishes a totals market.
        """
        payload = payload_with([entry(
                offers=[
                    offer(
                        label="Más/Menos de",
                        name="Over/Under",
                        offer_type_id=6,
                        outcomes=[
                            outcome(type_name="OT_OVER", label="Más de", odds=1760, line=2500),
                            outcome(type_name="OT_UNDER", label="Menos de", odds=2030, line=2500),
                        ],
                    )
                ]
            )
        ])
        with self.assertRaisesRegex(PafParseError, "No result-market quotes"):
            parse(payload)

    def test_rejects_payload_without_sports_mapping(self) -> None:
        """
        Reject a capture that is not a ``sports`` mapping.
        """
        with self.assertRaisesRegex(PafParseError, "sports"):
            parse('{"events": []}')

    def test_rejects_payload_that_is_not_json(self) -> None:
        """
        Reject a capture that is not JSON text.
        """
        with self.assertRaisesRegex(PafParseError, "not valid JSON"):
            parse("<html><body>Unavailable</body></html>")

    def test_rejects_event_without_two_participants(self) -> None:
        """
        Reject an event that does not name two participants.
        """
        document = json.loads(payload_with([entry(offers=[three_way_offer()])]))
        document["sports"][FIXTURE_HUB][0]["event"]["awayName"] = None
        with self.assertRaisesRegex(PafParseError, "does not name two participants"):
            parse(json.dumps(document))

    def test_rejects_event_naming_the_same_participant_twice(self) -> None:
        """
        Reject an event whose two sides read as the same participant.
        """
        document = json.loads(payload_with([entry(offers=[three_way_offer()])]))
        document["sports"][FIXTURE_HUB][0]["event"]["awayName"] = "Home Side"
        with self.assertRaisesRegex(PafParseError, "same participant twice"):
            parse(json.dumps(document))

    def test_rejects_listing_entry_without_an_event_object(self) -> None:
        """
        Reject a listing entry that holds no event document.
        """
        payload = json.dumps({"sports": {FIXTURE_HUB: [{"betOffers": []}]}})
        with self.assertRaisesRegex(PafParseError, "no event object"):
            parse(payload)

    def test_duplicate_events_across_hubs_are_deduplicated(self) -> None:
        """
        Drop an event repeated under another sport hub.
        """
        document = json.loads(payload_with([entry(offers=[three_way_offer()])]))
        document["sports"]["basketball"] = document["sports"][FIXTURE_HUB]
        quotes = parse(json.dumps(document))
        self.assertEqual(len(quotes), 3)


class PafSportResolverTests(unittest.TestCase):
    def test_known_breadcrumb_keys_resolve(self) -> None:
        """
        Map known provider breadcrumb keys to stable sport identifiers.
        """
        cases = {
            "football": "football",
            "tennis": "tennis",
            "basketball": "basketball",
            "american_football": "american_football",
            "australian_rules": "australian_football",
            "ice_hockey": "ice_hockey",
            "table_tennis": "table_tennis",
            "ufc_mma": "mma",
        }
        for key, expected in cases.items():
            with self.subTest(key=key):
                self.assertEqual(resolve_sport("IGNORED", [key]), expected)

    def test_game_level_breadcrumbs_resolve_to_esports(self) -> None:
        """
        Map the provider's game-level breadcrumbs to the esports sport.
        """
        self.assertEqual(resolve_sport("COUNTER_STRIKE", ["esports"]), "esports")
        self.assertEqual(resolve_sport("E_BASKETBALL", ["esports_basketball"]), "esports")

    def test_unknown_key_becomes_a_slug(self) -> None:
        """
        Turn an unknown breadcrumb into a slug instead of a bare unknown.
        """
        self.assertEqual(resolve_sport("KABADDI", ["Kabaddi World Cup"]), "kabaddi-world-cup")

    def test_empty_input_is_unknown(self) -> None:
        """
        Report an absent breadcrumb and code as unknown.
        """
        self.assertEqual(resolve_sport("", []), "unknown")


class PafCaptureTests(unittest.TestCase):
    def test_sport_link_pattern_extracts_the_sport_slug(self) -> None:
        """
        Recognise a sport hub route and read its provider slug.
        """
        match = SPORT_LINK_PATTERN.search("https://www.paf.es/apuestas#/sports-hub/football")
        self.assertIsNotNone(match)
        self.assertEqual(match.group("sport"), "football")

    def test_sport_link_pattern_ignores_nested_routes(self) -> None:
        """
        Ignore a route that addresses a single competition.
        """
        nested = "https://www.paf.es/apuestas#/sports-hub/football/england/premier_league"
        self.assertIsNone(SPORT_LINK_PATTERN.search(nested))

    def test_listing_matches_only_the_hub_it_belongs_to(self) -> None:
        """
        Accept a hub listing and reject another hub's payload.
        """
        own = f"https://eu.offering-api.kambicdn.com/offering/v2018/pafes/listView/football/all/all/all/{LISTING_FILE_NAME}?lang=es_ES"
        other = own.replace("/football/", "/tennis/")
        self.assertTrue(_is_listing(own, "football"))
        self.assertFalse(_is_listing(other, "football"))

    def test_listing_ignores_other_document_kinds(self) -> None:
        """
        Reject the competition and category documents of the same endpoint.
        """
        url = "https://eu.offering-api.kambicdn.com/offering/v2018/pafes/listView/football/all/all/all/competitions.json"
        self.assertFalse(_is_listing(url, "football"))

    def test_default_url_is_the_public_sportsbook_entry(self) -> None:
        """
        Navigate the capture to PAF's own sportsbook entry.
        """
        self.assertEqual(DEFAULT_URL, "https://www.paf.es/apuestas")


class PafConsoleTests(unittest.TestCase):
    def test_console_survives_unicode_provider_names(self) -> None:
        """
        Reconfigure a console stream so a legacy code page cannot abort a run.
        """
        stream = io.StringIO()
        configure_console()
        sys.stdout = stream
        try:
            print("Växjö IBK v Storvreta IBK")
        finally:
            sys.stdout = sys.__stdout__
        self.assertIn("Växjö IBK v Storvreta IBK", stream.getvalue())


class PafStorageTests(unittest.TestCase):
    def test_appends_jsonl_under_the_provider_tree(self) -> None:
        """
        Append quotes to a JSONL file under the provider directory.
        """
        quotes = parse()
        with TemporaryDirectory() as temp_dir:
            data_dir = Path(temp_dir)
            jsonl_path = append_quotes(data_dir, quotes, CAPTURED_AT, FORMAT_JSONL)
            append_quotes(data_dir, quotes[:1], CAPTURED_AT, FORMAT_JSONL)
            self.assertEqual(jsonl_path.parent.name, "paf")
            lines = jsonl_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 22)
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
            self.assertEqual(len(rows), 22)
            self.assertEqual(rows[0]["odds_decimal"], "6.4")


if __name__ == "__main__":
    unittest.main()
