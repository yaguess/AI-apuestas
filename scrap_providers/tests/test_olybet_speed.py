"""Checks that the OlyBet capture only leaves out routes with nothing to add."""

from __future__ import annotations

import unittest
from unittest import mock

from scrap_providers.providers.olybet import scraper as olybet


def event(event_id: int, bets: int, state: str = "pm", competition: int = 7) -> dict:
    """Build an event document holding a number of single-bet markets."""
    markets = [{"bets": [{"label": str(number)}]} for number in range(bets)]
    return {"id": event_id, "state": state, "competition": {"id": competition}, "markets": markets}


def competition(competition_id: int, events: int, bets: int) -> dict:
    """Build the menu entry of a competition."""
    url = f"/es/competicion/{competition_id}"
    return {"id": competition_id, "url": url, "nb_events": events, "nb_bets": bets}


def entry(menu: list[dict]) -> dict:
    """Build an entry document around a sport menu."""
    return {"tree": {"tree_compo_key": "menu_sport", "data": {"menu": menu}}}


class CompetitionSkipTest(unittest.TestCase):
    def requested(self, events: list[dict], events_total: int, bets_total: int) -> list[str]:
        """Walk one sport and one competition, returning the routes requested."""
        sport = {"id": 4, "url": "/es/deporte/4", "menu": [competition(7, events_total, bets_total)]}
        document = entry([sport])
        requested: list[str] = []

        def request(_page: object, route: str) -> dict:
            requested.append(route)
            data = {"last_minutes": {"events": events}}
            return {"url_key": route, "tree": {"tree_compo_key": "sport_page_featured", "data": data}}

        with mock.patch.object(olybet, "_request_document", request):
            olybet._coupon_pages(
                None, olybet._coupon_routes(document), olybet._competition_totals(document)
            )
        return requested

    def test_competition_held_in_full_is_not_requested(self) -> None:
        self.assertEqual(["/es/deporte/4"], self.requested([event(1, 3), event(2, 3)], 2, 6))

    def test_missing_event_is_requested(self) -> None:
        self.assertIn("/es/competicion/7", self.requested([event(1, 3)], 2, 6))

    def test_shortened_market_list_is_requested(self) -> None:
        self.assertIn("/es/competicion/7", self.requested([event(1, 6), event(2, 6)], 2, 212))

    def test_repeated_event_counts_once(self) -> None:
        self.assertIn("/es/competicion/7", self.requested([event(1, 3), event(1, 3)], 2, 6))

    def test_live_and_foreign_events_do_not_count(self) -> None:
        events = [event(1, 3), event(2, 3, state="live"), event(3, 3, competition=8)]
        self.assertIn("/es/competicion/7", self.requested(events, 2, 6))

    def test_menu_without_totals_is_requested(self) -> None:
        self.assertFalse(olybet._is_held(None, {}))
        self.assertFalse(olybet._is_held(olybet._CompetitionTotals(7, 0, 0), {7: {}}))


class SportSkipTest(unittest.TestCase):
    def sport_keys(self, sport_id: int, nested: list[dict]) -> list[str]:
        """Read the sport routes of a menu holding one sport."""
        return olybet._sport_keys(entry([{"id": sport_id, "url": "/es/deporte/x", "menu": nested}]))

    def test_outright_sport_with_single_bets_is_skipped(self) -> None:
        self.assertEqual([], self.sport_keys(18, [competition(1, 1, 1), competition(2, 1, 1)]))

    def test_outright_sport_pricing_several_bets_is_visited(self) -> None:
        self.assertEqual(["/es/deporte/x"], self.sport_keys(18, [competition(1, 12, 12)]))

    def test_outright_sport_without_competitions_is_visited(self) -> None:
        self.assertEqual(["/es/deporte/x"], self.sport_keys(18, []))

    def test_match_sport_is_always_visited(self) -> None:
        self.assertEqual(["/es/deporte/x"], self.sport_keys(3, [competition(1, 1, 1)]))


class PaceTest(unittest.TestCase):
    def test_every_request_still_waits_the_full_interval(self) -> None:
        page = mock.Mock()
        page.evaluate.return_value = {"status": 200, "text": "{}"}
        olybet._request_document(page, "/es")
        olybet._request_document(page, "/es")
        self.assertEqual([mock.call(900)] * 2, page.wait_for_timeout.call_args_list)


if __name__ == "__main__":
    unittest.main()
