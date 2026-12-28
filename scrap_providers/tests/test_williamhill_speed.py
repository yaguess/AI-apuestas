"""Offline tests for the William Hill walk inside the running application."""

from __future__ import annotations

import unittest
from unittest import mock

from scrap_providers.providers.williamhill import scraper as williamhill

MATCHES = "https://sports.williamhill.es/data/ngs/matches-competitions/matches/es-es/"


def response(sport_id: str, day: str, *, more: bool = False, events: int = 1) -> dict:
    """Build a captured matches response."""
    document = {
        "competitions": [{"events": []}] if events else [],
        "hasMore": more,
        "availableDays": [{"day": day, "date": "2026-12-28", "events": events}],
    }
    return {"url": f"{MATCHES}{sport_id}?day={day}", "document": document}


def running_walk() -> williamhill._CouponWalk:
    """Build a walk whose landing coupon was already captured."""
    walk = williamhill._CouponWalk(mock.Mock(url="https://x/partidos"), "https://x", 1)
    walk.sports.append({})
    walk._visited_sports.add("OB_SP9")
    return walk


class InAppWalkTests(unittest.TestCase):
    def show(self, responses: list[dict], sport_id: str = "", day: str = "") -> list[dict]:
        with (
            mock.patch.object(williamhill, "_settle", lambda _p, found, _w: found.extend(responses)),
            mock.patch.object(williamhill, "_load_every_page"),
        ):
            return running_walk()._show_documents("https://x/tenis", sport_id, day)

    def test_the_first_coupon_is_loaded(self) -> None:
        walk = williamhill._CouponWalk(mock.Mock(), "https://x", 1)
        self.assertEqual([], walk._show_documents("https://x", "", ""))
        walk.page.evaluate.assert_not_called()

    def test_own_documents_are_kept(self) -> None:
        landing = [response("OB_SP24", "today", events=0), response("OB_SP24", "tue")]
        self.assertEqual(landing, self.show(landing))
        day = [response("OB_SP24", "tue")]
        self.assertEqual(day, self.show(day, "OB_SP24", "tue"))

    def test_foreign_or_incomplete_documents_are_refused(self) -> None:
        self.assertEqual([], self.show([]))
        self.assertEqual([], self.show([response("OB_SP9", "today")]))
        self.assertEqual([], self.show([response("OB_SP24", "wed")], "OB_SP24", "tue"))
        self.assertEqual([], self.show([response("OB_SP27", "tue")], "OB_SP24", "tue"))
        self.assertEqual([], self.show([response("OB_SP24", "today", more=True)]))

    def test_an_unconfirmed_coupon_is_loaded_in_full(self) -> None:
        walk = running_walk()
        loaded = [response("OB_SP24", "today")]
        with (
            mock.patch.object(walk, "_show_documents", return_value=[]),
            mock.patch.object(walk, "_request_documents", return_value=loaded) as load,
        ):
            self.assertEqual(loaded, walk._capture_day("https://x/tenis"))
        load.assert_called_once_with("https://x/tenis")


class EmptyCouponTests(unittest.TestCase):
    def polls(self, document: dict) -> int:
        page = mock.Mock(url="https://x/partidos")
        williamhill._settle(page, [{"url": "x", "document": document}], 20_000)
        return page.wait_for_timeout.call_count

    def test_only_a_calendar_without_events_ends_the_wait_at_once(self) -> None:
        empty, held = {"day": "mon", "events": 0}, {"day": "tue", "events": 8}
        self.assertEqual(1, self.polls({"availableDays": [empty, empty]}))
        for document in ({}, {"availableDays": [empty, held]}, {"availableDays": [{"day": "mon"}]}):
            self.assertEqual(williamhill.EMPTY_DAY_POLLS, self.polls(document))


if __name__ == "__main__":
    unittest.main()
