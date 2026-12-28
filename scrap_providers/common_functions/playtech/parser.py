"""Turn a capture of the Playtech content feed into normalized result quotes.

A capture holds the feed's slices exactly as published. A result market is
recognised by the feed's own market type, never by its label. Selection texts
carry a side code after a separator (``{0}||1|0|``), and that code decides home,
draw, or away, because the display order is reversed for American sports.
Markets that are not exactly one complete result are ignored.
"""

from __future__ import annotations

import base64
import json
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from typing import NamedTuple
from zoneinfo import ZoneInfo

from ..constants import MARKET_1X2, MARKET_MONEYLINE, SELECTIONS_1X2, SELECTIONS_2WAY
from ..links import event_page_url
from ..models import Quote
from ..sports import is_sport_of_interest
from .decoder import Row, Tables, merge_slices
from .errors import FeedFormatError
from .site import PlaytechSite

# What: Capture key holding the moment the slices were requested.
# Business rule: Started matches are dropped against this moment, so parsing the
# same capture later gives the same quotes.
# Format: Lowercase object key; the value is an ISO 8601 timestamp.
REQUEST_TIME_KEY = "captured_at"

# What: Capture key holding the feed's slices in the order they are applied.
# Format: Lowercase object key; the value is a list of base64 strings.
SLICES_KEY = "slices"

# What: Timezone of the kickoff labels.
# Business rule: The feed publishes epoch seconds and the site shows Spanish time.
# Format: IANA timezone name.
FEED_DISPLAY_TIMEZONE = "Europe/Madrid"

# What: Attribute naming the sport of a top-level structure node.
# Format: Uppercase key of the feed's attribute table.
SPORT_ATTRIBUTE = "SPORT_ID"

# What: Feed market types of a full-match three-way result.
# Business rule: Halves, periods, boosted prices, and combined markets have types
# of their own, so the type alone separates them. The second type is used for
# fights.
# Format: Frozenset of four-letter feed codes.
THREE_WAY_TYPES = frozenset({"MRES", "MREP"})

# What: Feed market types of a full-match two-way result.
# Business rule: Draw-no-bet and set, map, or period winners have other types.
# Format: Frozenset of four-letter feed codes.
TWO_WAY_TYPES = frozenset({"H2HT", "HTOH"})

# What: Side codes of a selection, by the selection they stand for.
# Format: Dict of feed code to selection identifier.
SELECTION_BY_CODE = {"1": "home", "P1": "home", "X": "draw", "2": "away", "P2": "away"}

# What: Separator of the parts of a selection text, and the place of its code.
# Format: Single character, and a zero-based position after splitting on it.
CODE_SEPARATOR = "|"
CODE_POSITION = 2

# What: Divisor turning a feed price into a decimal price.
# Units: Feed price units per 1.00 of decimal odds.
ODDS_SCALE = Decimal(1000)

# What: Feed sport names that differ from the project's identifiers.
# Business rule: Names equal to the project's own need no entry, and a name the
# project does not list is reported and dropped.
# Format: Dict of feed sport name to project sport identifier.
SPORT_ALIASES = {
    "soccer": "football",
    "martial_arts": "mma",
    "kickboxing": "combat_sports",
    "field_hockey": "hockey",
    "waterpolo": "water_polo",
    "pool": "billiards",
    "jai_alai": "pelota",
}

# What: Words in a region name that mark video-game versions of a sport.
# Business rule: They share teams' names with real matches, so filing them under
# the real sport would create false arbitrage.
# Format: Tuple of (lowercase text, project sport identifier).
VIDEO_GAME_SPORTS = (
    ("esoccer", "esports_football"),
    ("efootball", "esports_football"),
    ("ebasket", "ebasket"),
    ("eamerican", "eamerican"),
)

# What: Words in a region or competition name whose matches are never read.
# Business rule: Computer-generated games are not the sport they imitate, and 3x3
# basketball is a different game from basketball.
# Format: Tuple of lowercase texts.
EXCLUDED_GROUP_WORDS = ("virtual", "simulated", "electronic", "3x3")

# What: Spanish weekday abbreviations indexed by ``datetime.weekday``.
# Format: Tuple of three-letter abbreviations, Monday first.
KICKOFF_WEEKDAYS = ("Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom")

# What: Spanish month abbreviations indexed by ``datetime.month - 1``.
# Format: Tuple of three-letter abbreviations.
KICKOFF_MONTHS = ("ene", "feb", "mar", "abr", "may", "jun",
                "jul", "ago", "sep", "oct", "nov", "dic")


class _Programme(NamedTuple):
    """
    Feed state after every slice was applied, indexed for reading events.

    Parameters
    ----------
    tables : Tables
        Rows of every table by identifier.
    sports : dict[int, str]
        Feed sport name by top-level structure node.
    markets : dict[int, list[Row]]
        Open result markets by event.
    results : dict[int, list[Row]]
        Selections by market.
    """

    tables: Tables
    sports: dict[int, str]
    markets: dict[int, list[Row]]
    results: dict[int, list[Row]]


class _EventContext(NamedTuple):
    """
    Metadata shared by every quote of one event.

    Parameters
    ----------
    sport : str
        Project sport identifier.
    competition : str
        Region and competition name.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.
    kickoff : datetime
        Kickoff in the site's timezone.
    event_url : str or None
        Match page.
    source_url : str
        URL associated with the capture.
    captured_at : datetime
        UTC capture timestamp.
    raw_file : str
        Source capture path.
    """

    sport: str
    competition: str
    home_team: str
    away_team: str
    kickoff: datetime
    event_url: str | None
    source_url: str
    captured_at: datetime
    raw_file: str


def parse_capture(
    site: PlaytechSite,
    payload: str,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str = "",
) -> list[Quote]:
    """
    Extract result-market quotes from a captured feed payload.

    Parameters
    ----------
    site : PlaytechSite
        Sportsbook the capture belongs to.
    payload : str
        JSON text of the capture.
    source_url : str
        URL associated with the capture.
    captured_at : datetime
        UTC timestamp recorded in the quotes.
    raw_file : str
        Source capture path.

    Returns
    -------
    list[Quote]
        Normalized quotes, each market fully priced.

    Raises
    ------
    site.parse_error
        If the capture cannot be decoded or holds no result market.
    """
    requested_at, programme = _read_capture(site, payload)
    quotes: list[Quote] = []
    for event in programme.tables["Event"].values():
        if not _is_open_before(event, programme, requested_at):
            continue
        context = _event_context(
            site,
            event,
            programme,
            source_url=source_url,
            captured_at=captured_at,
            raw_file=raw_file,
        )
        if context is not None:
            quotes.extend(_event_quotes(site, event, programme, context))
    if not quotes:
        raise site.parse_error(
            "No result-market quotes found. The provider may have changed its feed."
        )
    return quotes


def _read_capture(site: PlaytechSite, payload: str) -> tuple[datetime, _Programme]:
    """
    Read a capture into its request time and programme.

    Parameters
    ----------
    site : PlaytechSite
        Sportsbook the capture belongs to.
    payload : str
        JSON text of the capture.

    Returns
    -------
    tuple[datetime, _Programme]
        Moment the slices were requested, and the feed state they build.

    Raises
    ------
    site.parse_error
        If the capture does not follow the known format.
    """
    try:
        requested_at, slices = _load_capture(site, payload)
        return requested_at, _programme(merge_slices(slices))
    except FeedFormatError as exc:
        raise site.parse_error(str(exc)) from exc


def _load_capture(site: PlaytechSite, payload: str) -> tuple[datetime, list[bytes]]:
    """
    Read a capture into its request time and slices.

    Parameters
    ----------
    site : PlaytechSite
        Sportsbook the capture belongs to.
    payload : str
        JSON text of the capture.

    Returns
    -------
    tuple[datetime, list[bytes]]
        Moment the slices were requested, and the compressed slices.

    Raises
    ------
    FeedFormatError
        If the capture is not JSON or lacks either part.
    """
    try:
        document = json.loads(payload)
        requested_at = datetime.fromisoformat(document[REQUEST_TIME_KEY])
        slices = [base64.b64decode(content) for content in document[SLICES_KEY]]
    except (KeyError, TypeError, ValueError) as exc:
        raise FeedFormatError(f"Capture is not a {site.name} feed capture: {exc!r}") from exc
    return requested_at, slices


def _programme(tables: Tables) -> _Programme:
    """
    Index the merged tables for reading events.

    Parameters
    ----------
    tables : Tables
        Merged tables.

    Returns
    -------
    _Programme
        Tables with sports, result markets, and selections looked up by parent.
    """
    markets = [row for row in tables["Market"].values() if _is_open_result_market(row, tables)]
    wanted = {market["node_id"] for market in markets}
    results = [row for row in tables["Result"].values() if row["parent_node_id"] in wanted]
    return _Programme(tables, _sport_names(tables), _by_parent(markets), _by_parent(results))


def _by_parent(rows: list[Row]) -> dict[int, list[Row]]:
    """
    Group rows by the node they belong to.

    Parameters
    ----------
    rows : list[Row]
        Rows pointing at a parent node.

    Returns
    -------
    dict[int, list[Row]]
        Rows by parent node, in their original order.
    """
    groups: dict[int, list[Row]] = defaultdict(list)
    for row in rows:
        groups[row["parent_node_id"]].append(row)
    return groups


def _is_open_result_market(market: Row, tables: Tables) -> bool:
    """
    Report whether a market is an open full-match result.

    Parameters
    ----------
    market : Row
        Market row.
    tables : Tables
        Merged tables.

    Returns
    -------
    bool
        True when the market can be bet on, has no handicap, and is a result.
    """
    if not (market["is_active"] and market["is_displayed"]) or market["market_handicap"]:
        return False
    return _market_type(market, tables) in THREE_WAY_TYPES | TWO_WAY_TYPES


def _market_type(market: Row, tables: Tables) -> str:
    """
    Read the feed's type code of a market.

    Parameters
    ----------
    market : Row
        Market row.
    tables : Tables
        Merged tables.

    Returns
    -------
    str
        Type code, or an empty string when the feed does not describe it.
    """
    return tables["MarketType"].get(market["market_type_id"], {}).get("market_type", "")


def _sport_names(tables: Tables) -> dict[int, str]:
    """
    Read the feed's sport name of every node that declares one.

    Parameters
    ----------
    tables : Tables
        Merged tables.

    Returns
    -------
    dict[int, str]
        Sport name by structure node.
    """
    keys = {
        key for key, row in tables["AdditionalValueKey"].items() if row["key"] == SPORT_ATTRIBUTE
    }
    return {
        row["node_id"]: _text(tables, row["dictionary_id"])
        for row in tables["AdditionalValue"].values()
        if row["key_id"] in keys
    }


def _text(tables: Tables, text_id: int) -> str:
    """
    Read a text of the feed's dictionary.

    Parameters
    ----------
    tables : Tables
        Merged tables.
    text_id : int
        Dictionary identifier.

    Returns
    -------
    str
        Text with single spaces, or an empty string when it is not defined.
    """
    return " ".join(tables["DictionaryEntry"].get(text_id, {}).get("value", "").split())


def _is_open_before(event: Row, programme: _Programme, moment: datetime) -> bool:
    """
    Report whether a match is open for betting and has not started.

    Parameters
    ----------
    event : Row
        Event row.
    programme : _Programme
        Indexed feed state.
    moment : datetime
        Moment the capture was requested.

    Returns
    -------
    bool
        True for a displayed, active match that starts after the moment and is
        not flagged as in play.
    """
    if not (event["is_active"] and event["is_displayed"]):
        return False
    if event["start_date"] <= moment.timestamp():
        return False
    detail = programme.tables["NodesInPlayDetail"].get(event["node_id"], {}).get("data")
    return not (detail and json.loads(detail).get("inPlay"))


def _event_context(
    site: PlaytechSite,
    event: Row,
    programme: _Programme,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str,
) -> _EventContext | None:
    """
    Build the metadata shared by every quote of one event.

    Parameters
    ----------
    site : PlaytechSite
        Sportsbook the capture belongs to.
    event : Row
        Event row.
    programme : _Programme
        Indexed feed state.
    source_url : str
        URL associated with the capture.
    captured_at : datetime
        UTC capture timestamp.
    raw_file : str
        Source capture path.

    Returns
    -------
    _EventContext or None
        Event metadata, or None when the sport is out of scope or a participant
        has no name.
    """
    tables = programme.tables
    sport_node, groups = _event_groups(event, tables)
    feed_sport = programme.sports.get(sport_node, "")
    sport = resolve_sport(feed_sport, groups)
    home = _text(tables, event["participant_home_dictionary_id"])
    away = _text(tables, event["participant_away_dictionary_id"])
    if sport is None or not is_sport_of_interest(sport) or not home or not away:
        return None
    return _EventContext(
        sport=sport,
        competition=" - ".join(dict.fromkeys(groups)),
        home_team=home,
        away_team=away,
        kickoff=datetime.fromtimestamp(event["start_date"], ZoneInfo(FEED_DISPLAY_TIMEZONE)),
        event_url=event_page_url(source_url, site.event_path(feed_sport, event["node_id"])),
        source_url=source_url,
        captured_at=captured_at,
        raw_file=raw_file,
    )


def _event_groups(event: Row, tables: Tables) -> tuple[int, list[str]]:
    """
    Walk from an event up to its sport.

    Parameters
    ----------
    event : Row
        Event row.
    tables : Tables
        Merged tables.

    Returns
    -------
    tuple[int, list[str]]
        Structure node of the sport, and the names of the region and competition
        below it, broadest first.
    """
    names: list[str] = []
    node_id = event["parent_node_id"]
    while node := tables["Structure"].get(node_id):
        if not node["parent_node_id"]:
            break
        names.insert(0, _text(tables, node["dictionary_id"]))
        node_id = node["parent_node_id"]
    return node_id, names


def resolve_sport(feed_sport: str, groups: list[str]) -> str | None:
    """
    Map a feed sport and its groups to a project sport identifier.

    Parameters
    ----------
    feed_sport : str
        Feed sport name.
    groups : list[str]
        Region and competition names.

    Returns
    -------
    str or None
        Sport identifier, or None when the match is not the real sport.

    Note
    ----
    An unknown feed name is returned unchanged so the scope check reports it.
    """
    text = " ".join(groups).lower()
    for word, sport in VIDEO_GAME_SPORTS:
        if word in text:
            return sport
    if any(word in text for word in EXCLUDED_GROUP_WORDS):
        return None
    return SPORT_ALIASES.get(feed_sport, feed_sport)


def _event_quotes(
    site: PlaytechSite,
    event: Row,
    programme: _Programme,
    context: _EventContext,
) -> list[Quote]:
    """
    Build the quotes of an event's result markets.

    Parameters
    ----------
    site : PlaytechSite
        Sportsbook the capture belongs to.
    event : Row
        Event row.
    programme : _Programme
        Indexed feed state.
    context : _EventContext
        Metadata common to every quote of the event.

    Returns
    -------
    list[Quote]
        Quotes of at most one three-way and one two-way market.
    """
    quotes: dict[str, list[Quote]] = {}
    for market in programme.markets.get(event["node_id"], []):
        three_way = _market_type(market, programme.tables) in THREE_WAY_TYPES
        name = MARKET_1X2 if three_way else MARKET_MONEYLINE
        selections = SELECTIONS_1X2 if three_way else SELECTIONS_2WAY
        prices = _market_prices(programme.results.get(market["node_id"], []), programme.tables)
        if name not in quotes and prices.keys() == {selection for selection, _ in selections}:
            quotes[name] = [
                _quote(site, context, name, selection, label, prices[selection])
                for selection, label in selections
            ]
    return [quote for market_quotes in quotes.values() for quote in market_quotes]


def _market_prices(results: list[Row], tables: Tables) -> dict[str, Decimal]:
    """
    Read the price of every side of a market.

    Parameters
    ----------
    results : list[Row]
        Selections of the market.
    tables : Tables
        Merged tables.

    Returns
    -------
    dict[str, Decimal]
        Decimal price by selection identifier, or an empty dictionary when a
        selection has no usable price, no known side, or a repeated side.
    """
    prices: dict[str, Decimal] = {}
    for result in results:
        parts = _text(tables, result["dictionary_id"]).split(CODE_SEPARATOR)
        code = parts[CODE_POSITION] if len(parts) > CODE_POSITION else ""
        selection = SELECTION_BY_CODE.get(code)
        price = Decimal(tables["OddMap"].get(result["odd_map_id"], {}).get("dec", 0)) / ODDS_SCALE
        if selection is None or selection in prices or price <= 1:
            return {}
        prices[selection] = price
    return prices


def _quote(
    site: PlaytechSite,
    context: _EventContext,
    market: str,
    selection: str,
    label: str,
    price: Decimal,
) -> Quote:
    """
    Build one normalized quote.

    Parameters
    ----------
    site : PlaytechSite
        Sportsbook the capture belongs to.
    context : _EventContext
        Metadata common to every quote of the event.
    market : str
        Normalized market identifier.
    selection : str
        Selection identifier.
    label : str
        Conventional label, shown for the draw.
    price : Decimal
        Decimal price.

    Returns
    -------
    Quote
        Normalized quote.
    """
    names = {"home": context.home_team, "away": context.away_team}
    return Quote(
        provider=site.provider,
        sport=context.sport,
        competition=context.competition,
        event_name=f"{context.home_team} v {context.away_team}",
        home_team=context.home_team,
        away_team=context.away_team,
        event_date_label=_date_label(context.kickoff),
        event_time_local=context.kickoff.strftime("%H:%M"),
        market=market,
        selection=selection,
        selection_name=names.get(selection, label),
        odds_decimal=price,
        in_play=False,
        source_url=context.source_url,
        captured_at=context.captured_at,
        raw_file=context.raw_file,
        event_url=context.event_url,
    )


def _date_label(kickoff: datetime) -> str:
    """
    Format a kickoff date as a short Spanish label.

    Parameters
    ----------
    kickoff : datetime
        Kickoff in the site's timezone.

    Returns
    -------
    str
        Label such as ``Jue 24 dic``.
    """
    return f"{KICKOFF_WEEKDAYS[kickoff.weekday()]} {kickoff.day} {KICKOFF_MONTHS[kickoff.month - 1]}"
