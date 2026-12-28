"""Offline tests for the coupon requests the Luckia walk leaves out."""

from __future__ import annotations

import unittest
from unittest import mock

from scrap_providers.providers.luckia import scraper
from scrap_providers.providers.luckia.scraper import CompetitionRoute, CouponRead, CouponWalk

FOOTBALL = "https://www.luckia.es/apuestas/futbol/"
BOXING_ROUTE = CompetitionRoute("/apuestas/boxeo/combates/51524/?feedProviderId=1", "Combates")
DARTS_ROUTE = CompetitionRoute("/apuestas/dardos/pdc/540617/?feedProviderId=1", "PDC")
CYCLING_ROUTE = CompetitionRoute("/apuestas/ciclismo/tour/77/?feedProviderId=1", "Tour")


class FakePage:
    """Page that serves one HTML document per URL and records its waits."""

    def __init__(self, documents: dict[str, str] | None = None) -> None:
        self._documents = documents or {}
        self.url = ""
        self.waits: list[int] = []

    def content(self) -> str:
        return self._documents.get(self.url, "")

    def wait_for_timeout(self, milliseconds: int) -> None:
        self.waits.append(milliseconds)


class LuckiaWalkTest(unittest.TestCase):
    """The walk asks only for coupons that can hold a quote it lacks."""

    def setUp(self) -> None:
        self.asked: list[tuple[str, str]] = []
        self.opened: list[str] = []
        self.reads: dict[str, CouponRead] = {}

    def _walk(self, page: FakePage) -> CouponWalk:
        def goto(target, url, timeout_ms):
            self.opened.append(url)
            target.url = url
            return True

        def read(target, slug, route, competition, timeout_ms):
            self.asked.append((slug, route))
            return self.reads.get(route or slug, CouponRead(["<row>"], {}, {}))

        for name, fake in (("_goto", goto), ("_read_coupon", read), ("_point_frame", mock.Mock())):
            patcher = mock.patch.object(scraper, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        return CouponWalk(page, 1_000)

    def _learned(self, page: FakePage, **routes: list[CompetitionRoute]) -> CouponWalk:
        """Build a walk that already read a football hub listing ``routes``."""
        self.reads["futbol"] = CouponRead(["<row>"], {}, routes, frozenset({"51", "52"}), "51")
        walk = self._walk(page)
        walk.capture_sport("futbol", FOOTBALL)
        self.asked.clear()
        page.waits.clear()
        return walk

    def test_hub_missing_from_the_menu_is_not_asked_for(self) -> None:
        page = FakePage({"golf-url": 'path="apuestas/golf/55/"'})
        self._learned(page).capture_sport("golf", "golf-url")
        self.assertEqual([], self.asked)
        self.assertEqual([], page.waits)

    def test_hub_listed_in_the_menu_is_read_and_followed_by_a_rest(self) -> None:
        page = FakePage({"beisbol-url": 'path="apuestas/beisbol/52/"'})
        self._learned(page).capture_sport("beisbol", "beisbol-url")
        self.assertEqual([("beisbol", "")], self.asked)
        self.assertEqual([scraper.PAGE_PAUSE_MS], page.waits)

    def test_page_that_declares_no_hub_is_still_read(self) -> None:
        self._learned(FakePage()).capture_sport("golf", "golf-url")
        self.assertEqual([("golf", "")], self.asked)

    def test_hub_is_read_while_the_menu_is_unknown(self) -> None:
        page = FakePage({"golf-url": 'path="apuestas/golf/55/"'})
        self._walk(page).capture_sport("golf", "golf-url")
        self.assertEqual([("golf", "")], self.asked)

    def test_unlisted_hub_with_known_competitions_is_still_walked(self) -> None:
        page = FakePage({"dardos-url": 'path="apuestas/dardos/9/"'})
        self._learned(page, dardos=[DARTS_ROUTE]).capture_sport("dardos", "dardos-url")
        self.assertEqual([("dardos", ""), ("darts", DARTS_ROUTE.uri)], self.asked)

    def test_sport_the_parser_drops_is_not_opened(self) -> None:
        walk = self._learned(FakePage(), ciclismo=[CYCLING_ROUTE], dardos=[DARTS_ROUTE])
        walk.capture_sport("ciclismo", "ciclismo-url")
        self.assertEqual([FOOTBALL], self.opened)
        walk.capture_remaining_sports({"football"})
        self.assertEqual([("darts", DARTS_ROUTE.uri)], self.asked)

    def test_competition_already_read_as_the_hub_is_not_repeated(self) -> None:
        self.reads["boxeo"] = CouponRead(["<row>"], {}, {}, node="51524")
        self._learned(FakePage(), boxeo=[BOXING_ROUTE]).capture_sport("boxeo", "boxeo-url")
        self.assertEqual([("boxeo", "")], self.asked)

    def test_competition_is_read_when_its_hub_rendered_no_row(self) -> None:
        self.reads["boxeo"] = CouponRead([], {}, {}, node="51524")
        self._learned(FakePage(), boxeo=[BOXING_ROUTE]).capture_sport("boxeo", "boxeo-url")
        self.assertEqual([("boxeo", ""), ("boxing", BOXING_ROUTE.uri)], self.asked)

    def test_walk_ends_without_a_rest(self) -> None:
        page = FakePage()
        self._learned(page, dardos=[DARTS_ROUTE]).capture_remaining_sports({"football"})
        self.assertEqual([], page.waits)


class LuckiaRouteNodeTest(unittest.TestCase):
    """Routes are compared by the number that closes them."""

    def test_reads_the_node_of_hubs_and_competitions(self) -> None:
        host = "https://apuestas.luckia.es/"
        for route, node in {
            f"{host}apuestas/deportes-de-combate/boxeo/51524/": "51524",
            BOXING_ROUTE.uri: "51524",
            "/apuestas/formula-1/1000004/?date=sve": "1000004",
            host: "",
        }.items():
            self.assertEqual(node, scraper._route_node(route), route)


if __name__ == "__main__":
    unittest.main()
