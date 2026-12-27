"""Offline tests for the sport coverage of the provider captures."""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from scrap_providers.providers.betfair import parser as betfair_parser
from scrap_providers.providers.betfair import scraper as betfair
from scrap_providers.providers.bwin import scraper as bwin
from scrap_providers.providers.bwin.parser import resolve_sport as resolve_bwin_sport
from scrap_providers.providers.olybet import parser as olybet_parser
from scrap_providers.providers.olybet import scraper as olybet
from scrap_providers.providers.williamhill import scraper as williamhill

PROVIDERS_DIR = Path(__file__).resolve().parents[1] / "providers"
DOUBLE_ENCODED = re.compile("[\u00c2\u00c3][\u0080-\u00bf]")


def betfair_card(urn: str, market_type: str) -> dict:
    """Build a priced Betfair card."""
    runners = [{"odds": {"decimal": 1.5}}, {"odds": {"decimal": 2.5}}]
    market = {"marketType": market_type, "sportsbookRunners": runners}
    return {
        "__typename": "EventMarketCard",
        "urn": urn,
        "displayRunners": {"sportsbook": {"market": market}},
    }


class BetfairCoverageTest(unittest.TestCase):
    def test_reads_cards_nested_in_a_card_group(self) -> None:
        group = {"full": {"edges": [{"node": betfair_card("a", "MATCH_ODDS")}]}}
        body = json.dumps({"data": {"Cards": [group, betfair_card("b", "MONEY_LINE")]}})
        self.assertEqual(["a", "b"], [card["urn"] for card in betfair._merge_cards([body])])

    def test_plain_result_replaces_two_goal_advantage(self) -> None:
        bodies = [
            json.dumps(betfair_card("a", market))
            for market in ("FULL_TIME_RESULT_-_2_UP", "MATCH_ODDS", "FULL_TIME_RESULT_-_2_UP")
        ]
        (card,) = betfair._merge_cards(bodies)
        self.assertEqual("MATCH_ODDS", betfair._card_market(card)["marketType"])

    def test_menu_skips_outright_sports(self) -> None:
        links = ["tenis/s-2", "golf/s-3", "tenis/s-2", "dardos/x/c-9", "dardos/s-3503"]
        self.assertEqual(["tenis/s-2", "dardos/s-3503"], betfair._sport_links(links))

    def test_sport_pages_exclude_other_sports(self) -> None:
        coupon = "cuotas/hoy/cpn-Y8%2Fs%2F1?d=x"
        links = [
            "rugby/seis/c-1",
            "f%C3%BAtbol/liga/c-2",
            coupon,
            "cuotas/hoy/cpn-Z%2Fs%2F7522?d=x",
        ]
        self.assertEqual(
            [coupon, "f%C3%BAtbol/liga/c-2"],
            betfair._sport_pages(links, "f%C3%BAtbol/s-1"),
        )

    def test_accented_sport_names_resolve(self) -> None:
        self.assertEqual("american_football", betfair_parser.resolve_sport(6423, "Fútbol Americano"))


class BwinCoverageTest(unittest.TestCase):
    def test_directory_keeps_head_to_head_sports(self) -> None:
        hrefs = ["/es/sports/f%C3%BAtbol-4", "/es/sports/biatl%C3%B3n-64", "/es/sports/todas"]
        self.assertEqual(["fútbol-4"], bwin.sport_routes_from(hrefs))

    def test_sport_route_opens_the_whole_coupon(self) -> None:
        self.assertEqual("https://www.bwin.es/es/sports/tenis-5/apuestas", bwin._absolute_url("tenis-5"))

    def test_futsal_resolves(self) -> None:
        self.assertEqual("futsal", resolve_bwin_sport("fútbol-sala-70"))


class OlybetCoverageTest(unittest.TestCase):
    def test_competitions_skip_outrights(self) -> None:
        def competition(name: str, bets: int) -> dict:
            return {"url": f"/es/competicion/{name}", "nb_bets": bets}

        nested = [{"url": "/es/categoria/1", "menu": [competition("a", 9), competition("b", 1)]}]
        menu = [{"id": 13, "menu": nested}, {"id": 18, "menu": [competition("golf", 9)]}]
        document = {"tree": {"tree_compo_key": "menu_sport", "data": {"menu": menu}}}
        self.assertEqual(["/es/competicion/a"], olybet._competition_keys(document))

    def test_result_labels_are_accented(self) -> None:
        self.assertIn("¿Quién ganará el partido?", olybet_parser.RESULT_MARKET_LABELS)


class WilliamhillCoverageTest(unittest.TestCase):
    URL = "https://sports.williamhill.es/betting/es-es/ufc-mma/partidos/competicion/hoy/ganador-del-partido"

    def test_remaining_days_skip_empty_and_captured(self) -> None:
        calendar = [
            {"day": "mon", "date": "2026-12-28", "events": 3},
            {"day": "tue", "date": "2026-12-29", "events": 0},
            {"day": "wed", "date": "2026-12-30", "events": 1},
            {"day": "sun", "date": "2026-12-27", "events": 5},
            {"day": "future", "date": "2027-01-03", "events": 9},
        ]
        responses = [
            {"url": "https://x/matches/es-es/OB_SP25?day=today", "document": {}},
            {"url": "https://x/matches/es-es/OB_SP25?day=mon", "document": {"availableDays": calendar}},
        ]
        self.assertEqual(["wed", "future"], williamhill._remaining_days(responses))

    def test_outright_sport_has_no_further_day(self) -> None:
        self.assertEqual([], williamhill._remaining_days([{"url": "x", "document": {}}]))

    def test_day_url_changes_only_the_day(self) -> None:
        self.assertEqual(self.URL.replace("/hoy/", "/futuro/"), williamhill._day_url(self.URL, "future"))


class EncodingTest(unittest.TestCase):
    def test_covered_parsers_hold_no_double_encoded_text(self) -> None:
        for provider in ("betfair", "bwin", "olybet", "sportium", "williamhill"):
            text = (PROVIDERS_DIR / provider / "parser.py").read_text(encoding="utf-8")
            self.assertIsNone(DOUBLE_ENCODED.search(text), provider)


if __name__ == "__main__":
    unittest.main()
