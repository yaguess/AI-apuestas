"""Parse Altenar captures into normalized full-match result quotes.

An event list holds flat ``events``, ``markets``, ``odds``, ``competitors``,
``champs``, ``categories``, and ``sports`` joined by id. A match-page document
holds the markets of one event in the same terms. When the capture has the match
page of an event, only that page prices it, because it is the later reading.
"""

from __future__ import annotations

import json
from datetime import datetime
from decimal import ROUND_DOWN, Decimal
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from ..constants import MARKET_1X2
from ..links import event_page_url
from ..models import Quote
from .feed import CAPTURED_AT_KEY, DETAILS_KEY, EVENTS_KEY
from .markets import (
    AWAY_ODD_TYPE,
    HOME_ODD_TYPE,
    ODD_TYPES_BY_MARKET,
    market_odd_ids,
    result_market,
)
from .site import AltenarSite

# What: Timezone of the kickoff labels.
# Business rule: The feed publishes UTC while the sites show Spanish time.
# Format: Time zone object.
KICKOFF_TIMEZONE = ZoneInfo("Europe/Madrid")

# What: Spanish weekday and month abbreviations of the kickoff labels.
# Business rule: Labels read as the ones other providers record.
# Format: Tuples starting on Monday and in January.
WEEKDAYS = ("Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom")
MONTHS = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")

# What: Status of an odd that accepts bets, and of an event not yet started.
# Business rule: Suspended prices and matches in play are never quoted.
# Format: Platform status codes.
OPEN_ODD_STATUS = 0
PRE_MATCH_STATUS = 0

# What: Precision of the prices the sites show.
# Business rule: The feed sends four decimals and the sites cut them to two, so
# 1.6061 reads 1.60. The shown price is recorded: it matches the page and never
# overstates a return.
# Units: Decimal odds.
SHOWN_PRICE_STEP = Decimal("0.01")

# What: Name of the draw selection.
# Business rule: Every provider labels the draw the same way.
# Format: Single-character label.
DRAW_NAME = "X"


class _Capture(NamedTuple):
    """
    Provenance and match pages shared by every event of a capture.

    Parameters
    ----------
    site : AltenarSite
        Sportsbook the capture belongs to.
    source_url : str
        URL associated with the capture.
    captured_at : datetime
        UTC timestamp recorded in the quotes.
    read_at : datetime
        UTC time the prices were read, which decides what had started.
    raw_file : str
        Source capture path.
    details : dict[str, Any]
        Match-page documents by event id.
    """

    site: AltenarSite
    source_url: str
    captured_at: datetime
    read_at: datetime
    raw_file: str
    details: dict[str, Any]


class _Fixture(NamedTuple):
    """
    Identity of one pre-match event.

    Parameters
    ----------
    event_id : Any
        Platform event id.
    sport : str
        Normalized sport identifier.
    competition : str
        Region and competition name.
    home_id : Any
        Platform id of the home participant.
    away_id : Any
        Platform id of the away participant.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.
    kickoff : datetime
        Kickoff in Spanish time.
    """

    event_id: Any
    sport: str
    competition: str
    home_id: Any
    away_id: Any
    home_team: str
    away_team: str
    kickoff: datetime


def parse_capture(
    site: AltenarSite,
    payload: str,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str = "",
) -> list[Quote]:
    """
    Extract result-market quotes from a capture.

    Parameters
    ----------
    site : AltenarSite
        Sportsbook the capture belongs to.
    payload : str
        JSON text written by the live capture.
    source_url : str
        URL associated with the capture.
    captured_at : datetime
        UTC timestamp recorded in the quotes.
    raw_file : str
        Source capture path.

    Returns
    -------
    list[Quote]
        Quotes of every fully priced result market, without repeated events.

    Raises
    ------
    site.parse_error
        If the payload is malformed or gives no quotes.
    """
    try:
        document = json.loads(payload)
        capture = _Capture(
            site,
            source_url,
            captured_at,
            datetime.fromisoformat(document[CAPTURED_AT_KEY]),
            raw_file,
            document[DETAILS_KEY],
        )
        quotes = _capture_quotes(document[EVENTS_KEY], capture)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise site.parse_error(
            f"{site.name} capture does not have the expected shape: {exc!r}"
        ) from exc
    if not quotes:
        raise site.parse_error(f"No result-market quotes found in the {site.name} capture")
    return quotes


def _capture_quotes(documents: dict[str, Any], capture: _Capture) -> list[Quote]:
    """
    Build the quotes of every event list.

    Parameters
    ----------
    documents : dict[str, Any]
        Event-list documents by site sport id.
    capture : _Capture
        Provenance and match pages.

    Returns
    -------
    list[Quote]
        Quotes in capture order, each event once.
    """
    events = {
        event["id"]: (event, tables)
        for tables in map(_Tables, documents.values())
        for event in tables.events()
    }
    return [
        quote
        for event, tables in events.values()
        for quote in _event_quotes(event, tables, capture)
    ]


class _Tables:
    """
    Records of a feed document, found by id.

    Parameters
    ----------
    document : dict[str, Any]
        Event-list or match-page document.
    """

    def __init__(self, document: dict[str, Any]) -> None:
        self._document = document
        self._by_id: dict[str, dict[Any, dict[str, Any]]] = {}

    def events(self) -> list[dict[str, Any]]:
        """
        List the events of an event-list document.

        Returns
        -------
        list[dict[str, Any]]
            Event records.
        """
        return self._document["events"]

    def find(self, table: str, record_id: Any) -> dict[str, Any]:
        """
        Find one record.

        Parameters
        ----------
        table : str
            Name of the document list.
        record_id : Any
            Platform id of the record.

        Returns
        -------
        dict[str, Any]
            The record, or an empty one when the document lacks it.
        """
        if table not in self._by_id:
            records = self._document.get(table) or []
            self._by_id[table] = {record["id"]: record for record in records}
        return self._by_id[table].get(record_id, {})

    def fixture(self, event: dict[str, Any], capture: _Capture) -> _Fixture | None:
        """
        Identify an event that can be quoted.

        Parameters
        ----------
        event : dict[str, Any]
            Event record.
        capture : _Capture
            Site and time of the capture.

        Returns
        -------
        _Fixture | None
            The match, or None when it is out of scope, has started, or does
            not have two named participants.
        """
        sport_record = self.find("sports", event["sportId"])
        sport = capture.site.sport_in_scope(sport_record.get("typeId"), sport_record.get("name"))
        kickoff = datetime.fromisoformat(event["startDate"])
        if sport is None or event.get("status") != PRE_MATCH_STATUS or kickoff <= capture.read_at:
            return None
        ids = event.get("competitorIds") or []
        names = [_text(self.find("competitors", i).get("name")) for i in ids]
        if len(names) != 2 or not all(names):
            return None
        return _Fixture(
            event["id"], sport, self._competition(event), *ids, *names,
            kickoff.astimezone(KICKOFF_TIMEZONE),
        )

    def _competition(self, event: dict[str, Any]) -> str:
        """
        Name the competition of an event.

        Parameters
        ----------
        event : dict[str, Any]
            Event record.

        Returns
        -------
        str
            Region and competition, such as ``Inglaterra - Premier League``.
        """
        names = (
            self.find("categories", event.get("catId")).get("name"),
            self.find("champs", event.get("champId")).get("name"),
        )
        return " - ".join(_text(name) for name in names if name)

    def result_prices(self, market: dict[str, Any], fixture: _Fixture) -> list[Decimal] | None:
        """
        Read the prices of a complete, open result market.

        Parameters
        ----------
        market : dict[str, Any]
            Market record.
        fixture : _Fixture
            Match the market belongs to.

        Returns
        -------
        list[Decimal] | None
            Prices in selection order, or None when the market is not a result,
            an outcome is missing or suspended, or a side names another team.
        """
        kind = result_market(market)
        odds = [self.find("odds", odd_id) for odd_id in market_odd_ids(market)]
        odds.sort(key=lambda odd: odd.get("typeId") or 0)
        if kind is None or tuple(o.get("typeId") for o in odds) != ODD_TYPES_BY_MARKET[kind]:
            return None
        if not all(_names_its_side(odd, fixture) for odd in odds):
            return None
        prices = [_open_price(odd) for odd in odds]
        return None if None in prices else prices


def _event_quotes(
    event: dict[str, Any],
    tables: _Tables,
    capture: _Capture,
) -> list[Quote]:
    """
    Build the quotes of one event.

    Parameters
    ----------
    event : dict[str, Any]
        Its record in the event list.
    tables : _Tables
        Event list holding the event.
    capture : _Capture
        Provenance and match pages.

    Returns
    -------
    list[Quote]
        Quotes of at most one three-way and one two-way result.
    """
    fixture = tables.fixture(event, capture)
    if fixture is None:
        return []
    return [
        quote
        for market, prices in _event_results(fixture, event, tables, capture).items()
        for quote in _market_quotes(market, prices, fixture, capture)
    ]


def _event_results(
    fixture: _Fixture,
    event: dict[str, Any],
    tables: _Tables,
    capture: _Capture,
) -> dict[str, list[Decimal]]:
    """
    Read the result prices of one match.

    Parameters
    ----------
    fixture : _Fixture
        Match to read.
    event : dict[str, Any]
        Its record in the event list.
    tables : _Tables
        Event list holding the match.
    capture : _Capture
        Match pages of the capture.

    Returns
    -------
    dict[str, list[Decimal]]
        Prices in selection order by normalized market identifier.
    """
    details = capture.details.get(str(fixture.event_id))
    if details is None:
        markets = [tables.find("markets", market_id) for market_id in event["marketIds"]]
    else:
        tables, markets = _Tables(details), details["markets"]
    prices_by_market: dict[str, list[Decimal]] = {}
    for market in markets:
        prices = tables.result_prices(market, fixture)
        if prices is not None:
            prices_by_market.setdefault(result_market(market), prices)
    return prices_by_market


def _market_quotes(
    market: str,
    prices: list[Decimal],
    fixture: _Fixture,
    capture: _Capture,
) -> list[Quote]:
    """
    Build the quotes of one result market.

    Parameters
    ----------
    market : str
        Normalized market identifier.
    prices : list[Decimal]
        Prices in selection order.
    fixture : _Fixture
        Match the market belongs to.
    capture : _Capture
        Provenance of the prices.

    Returns
    -------
    list[Quote]
        One quote per selection, home first.
    """
    selections = [("home", fixture.home_team), ("away", fixture.away_team)]
    if market == MARKET_1X2:
        selections.insert(1, ("draw", DRAW_NAME))
    kickoff = fixture.kickoff
    return [
        Quote(
            provider=capture.site.provider,
            sport=fixture.sport,
            competition=fixture.competition,
            event_name=f"{fixture.home_team} v {fixture.away_team}",
            home_team=fixture.home_team,
            away_team=fixture.away_team,
            event_date_label=f"{WEEKDAYS[kickoff.weekday()]} {kickoff.day} {MONTHS[kickoff.month - 1]}",
            event_time_local=kickoff.strftime("%H:%M"),
            market=market,
            selection=selection,
            selection_name=name,
            odds_decimal=price,
            in_play=False,
            source_url=capture.source_url,
            captured_at=capture.captured_at,
            raw_file=capture.raw_file,
            event_url=event_page_url(
                capture.site.page_url, capture.site.event_path(fixture.event_id)
            ),
        )
        for (selection, name), price in zip(selections, prices, strict=True)
    ]


def _names_its_side(odd: dict[str, Any], fixture: _Fixture) -> bool:
    """
    Check that an outcome belongs to the participant of its side.

    Parameters
    ----------
    odd : dict[str, Any]
        Odd record.
    fixture : _Fixture
        Match the odd belongs to.

    Returns
    -------
    bool
        False when the odd names the other participant.
    """
    expected = {HOME_ODD_TYPE: fixture.home_id, AWAY_ODD_TYPE: fixture.away_id}
    side = expected.get(odd.get("typeId"))
    return odd.get("competitorId") in (None, side)


def _open_price(odd: dict[str, Any]) -> Decimal | None:
    """
    Read the price a visitor is shown for an outcome.

    Parameters
    ----------
    odd : dict[str, Any]
        Odd record.

    Returns
    -------
    Decimal | None
        Decimal odds above one, or None when the outcome is suspended.
    """
    if odd.get("oddStatus") != OPEN_ODD_STATUS or not odd.get("price"):
        return None
    price = Decimal(str(odd["price"])).quantize(SHOWN_PRICE_STEP, rounding=ROUND_DOWN)
    return price if price > 1 else None


def _text(value: Any) -> str:
    """
    Collapse provider text into single-spaced words.

    Parameters
    ----------
    value : Any
        Text to collapse.

    Returns
    -------
    str
        Trimmed text, empty when there is none.
    """
    return " ".join(str(value or "").split())
