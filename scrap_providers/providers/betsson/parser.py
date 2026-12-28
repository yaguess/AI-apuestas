"""Parse Betsson event rows into normalized result-market quotes.

Betsson renders its sportsbook as a client-side widget whose coupon lives in
shadow roots, so a capture holds the flattened DOM the widget produced rather
than a server-rendered page. Every event shares one row shape, and the market is
identified by the template code the widget appends to the market id:

==================  ==============  ========
Market id suffix    Market          Prices
==================  ==============  ========
``MW3W``            ``1X2``         3
``ESFMWINNER3W``    ``1X2``         3
``MW2W``            ``moneyline``   2
``ESMW2W``          ``moneyline``   2
``ESNMOWINNER2W``   ``moneyline``   2
==================  ==============  ========

Totals, spreads, and handicap rows are skipped: they either carry a line value
the schema does not model, or they are not a result market.
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, NamedTuple

from bs4 import BeautifulSoup, Tag

from ...common_functions.constants import (
    ROW_LINK_SELECTOR,
    MARKET_1X2,
    MARKET_MONEYLINE,
    SELECTIONS_1X2,
    SELECTIONS_2WAY,
)
from ...common_functions.links import event_page_url
from ...common_functions.models import Quote
from ...common_functions.sports import is_sport_of_interest
from .errors import BetssonError, BetssonParseError
from .storage import PROVIDER, append_quotes

# What: Attribute marking one captured Betsson event group.
# Business rule: The parser only reads groups a capture produced, so unrelated
# markup in a saved page cannot invent quotes.
# Format: Bare HTML attribute name.
GROUP_ATTRIBUTE = "data-betsson-group"

# What: Attribute naming the sport a captured group belongs to.
# Business rule: Betsson identifies a sport by route slug, which the capture
# records so the parser can normalize it without re-deriving the page URL.
# Format: Bare HTML attribute name.
SPORT_ATTRIBUTE = "data-betsson-sport"

# What: Attribute naming the page a captured group came from.
# Business rule: Quotes must record where they were observed, which can differ
# from the URL passed to the parser.
# Format: Bare HTML attribute name.
SOURCE_ATTRIBUTE = "data-betsson-source"

# What: CSS selector for a captured event group wrapper.
# Business rule: Only wrapper groups are parsed.
# Format: CSS attribute selector.
GROUP_SELECTOR = f"[{GROUP_ATTRIBUTE}]"

# What: CSS selector for one event row.
# Business rule: Betsson renders every coupon event as this custom element, in
# the capture as well as in the live page.
# Format: CSS type selector.
EVENT_SELECTOR = "obg-event-row-container"

# What: CSS selector for the competition name inside an event row.
# Business rule: The row header names the competition, and it is the only place
# the competition appears for an event.
# Format: CSS attribute selector.
COMPETITION_SELECTOR = '[test-id="event-info.header-container.competition-name"]'

# What: CSS selector for one participant name.
# Business rule: A result market needs exactly two named participants.
# Format: CSS attribute selector.
PARTICIPANT_SELECTOR = '[test-id="event-info.participant-name"]'

# What: CSS selector for the kickoff element of a pre-match row.
# Business rule: Only pre-match rows carry a countdown element; in-play rows
# carry a match clock instead, so its presence separates the two.
# Format: CSS element-attribute selector.
KICKOFF_SELECTOR = 'time[test-id="event-countdown.time"]'

# What: Attribute carrying a machine-readable kickoff stamp.
# Business rule: The stamp proves the row is pre-match even when the visible
# label is a relative one, so a row without it is not trusted.
# Format: Bare HTML attribute name.
KICKOFF_ATTRIBUTE = "datetime"

# What: CSS selector matching any market of an event row.
# Business rule: Market identity comes from the market id suffix of these
# elements.
# Format: CSS type selector.
MARKET_SELECTOR = "obg-event-row-market-container"

# What: CSS selector matching one market selection.
# Business rule: Selection identity and price are read from these elements.
# Format: CSS type selector.
SELECTION_SELECTOR = "obg-selection-container"

# What: Attribute carrying the provider market id.
# Business rule: Its trailing segment is the market template code the parser
# switches on.
# Format: Bare HTML attribute name.
MARKET_ID_ATTRIBUTE = "market-id"

# What: Attribute carrying the provider selection id.
# Business rule: Its trailing segment names the outcome the price belongs to.
# Format: Bare HTML attribute name.
SELECTION_ID_ATTRIBUTE = "selection-id"

# What: CSS selector for the price of one selection.
# Business rule: Decimal odds are read from this element, which holds the
# formatted price without any selection label.
# Format: CSS attribute selector.
PRICE_SELECTOR = '[test-id="odds"]'

# What: Separator inside provider market and selection ids.
# Business rule: The last segment of an id is the code or outcome the parser
# reads.
# Format: Single-character id separator.
ID_SEPARATOR = "-"

# What: Class marking an event row as already in play.
# Business rule: In-play prices are out of scope, and the widget marks those
# rows rather than removing them.
# Format: Lowercase CSS class name.
IN_PLAY_CLASS = "live"

# What: Template codes of markets that resolve a match result.
# Business rule: Each code maps to the normalized market and the selection
# identifiers the schema declares, so both the code and the rendered outcomes
# must agree before a price becomes a quote.
# Format: Dict of provider template code to (market identifier, selections).
RESULT_MARKET_BY_CODE = {
    "MW3W": (MARKET_1X2, SELECTIONS_1X2),
    "ESFMWINNER3W": (MARKET_1X2, SELECTIONS_1X2),
    "MW2W": (MARKET_MONEYLINE, SELECTIONS_2WAY),
    "ESMW2W": (MARKET_MONEYLINE, SELECTIONS_2WAY),
    "ESNMOWINNER2W": (MARKET_MONEYLINE, SELECTIONS_2WAY),
}

# What: Pattern of a kickoff label that names a date and a time.
# Business rule: Betsson prints a scheduled kickoff as a date followed by the
# local time, and both parts must be present to date a quote.
# Format: Regular expression with named groups label and time.
KICKOFF_LABEL_PATTERN = re.compile(r"^(?P<label>[^,]+),\s*(?P<time>\d{1,2}:\d{2})$")

# What: Pattern of a kickoff label that only names a relative day.
# Business rule: Betsson prints near kickoffs as a relative day and the local
# time, so the day word is used as the date label.
# Format: Regular expression with named groups label and time.
KICKOFF_DAY_PATTERN = re.compile(r"^(?P<label>[^:]+?)\s+(?P<time>\d{1,2}:\d{2})$")

# What: Pattern of a provider value that cannot be used as a price.
# Business rule: Betsson prints a dash for a selection it is not offering, and
# that selection must not become a quote.
# Format: Regular expression matched against the trimmed price text.
UNAVAILABLE_PRICE_PATTERN = re.compile(r"^[-\u2013\u2014]+$")

# What: Betsson route slug to normalized sport identifier.
# Business rule: Route slugs are stable, provider-independent sources of the
# sport, so every Betsson quote is attributed the way another provider would
# attribute it.
# Format: Dict of lowercase route slug to lowercase sport identifier.
SPORT_BY_SLUG = {
    "futbol": "football",
    "futbol-americano": "american_football",
    "futsal": "futsal",
    "baloncesto": "basketball",
    "tenis": "tennis",
    "balonmano": "handball",
    "voleibol": "volleyball",
    "waterpolo": "water_polo",
    "hockey-sobre-hielo": "ice_hockey",
    "beisbol": "baseball",
    "dardos": "darts",
    "snooker": "snooker",
    "tenis-de-mesa": "table_tennis",
    "boxeo": "boxing",
    "artes-marciales-mixtas": "mma",
    "esports": "esports",
    "formula-1": "formula_1",
    "deportes-de-motor": "motorsports",
    "cricket": "cricket",
    "rugby": "rugby_union",
    "rugby-union": "rugby_union",
    "rugby-league": "rugby_league",
    "bandy": "bandy",
    "floorball": "floorball",
    "billar": "billiards",
    "ajedrez": "chess",
    "deportes-gaelicos": "gaelic_games",
    "discgolf": "disc_golf",
    "deportes-de-invierno": "winter_sports",
    "lacrosse": "lacrosse",
    "reglas-australianas": "australian_football",
    "speedway": "speedway",
}


class EventContext(NamedTuple):
    """
    Everything about one event that its markets share.

    Parameters
    ----------
    sport : str
        Normalized sport identifier.
    competition : str
        Competition name from the row header.
    event_name : str
        Display name of the event.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.
    date_label : str
        Provider date label, such as ``26 dic``.
    event_time : str
        Provider local kickoff time, such as ``18:30``.
    source_url : str
        URL the event was captured from.
    captured_at : datetime
        UTC capture timestamp.
    raw_file : str
        Source capture path.
    event_url : str or None
        Provider page of the match, when the row links to it.

    Note
    ----
    Keeping the shared fields here stops each market helper from threading ten
    parameters of its own.
    """

    sport: str
    competition: str
    event_name: str
    home_team: str
    away_team: str
    date_label: str
    event_time: str
    source_url: str
    captured_at: datetime
    raw_file: str
    event_url: str | None


def resolve_sport(slug: str) -> str:
    """
    Map a Betsson route slug to a stable sport identifier.

    Parameters
    ----------
    slug : str
        Route slug, such as ``futbol-americano``.

    Returns
    -------
    str
        Stable sport identifier, or a slug derived from the input.

    Note
    ----
    Unknown slugs become a slug rather than a bare ``unknown``, so a new sport
    stays distinguishable instead of hiding among the rest.
    """
    name = _clean_text(slug).lower()
    if not name:
        return "unknown"
    if name in SPORT_BY_SLUG:
        return SPORT_BY_SLUG[name]
    return ID_SEPARATOR.join(part for part in name.replace("/", " ").split() if part) or "unknown"


def _clean_text(value: str | None) -> str:
    """
    Collapse provider text into single-spaced words.

    Parameters
    ----------
    value : str or None
        Text to collapse.

    Returns
    -------
    str
        Trimmed text with runs of whitespace collapsed to one space.
    """
    return " ".join((value or "").replace("\xa0", " ").split())


def _kickoff_labels(event: Tag) -> tuple[str, str] | None:
    """
    Read the kickoff label from a pre-match event row.

    Parameters
    ----------
    event : bs4.element.Tag
        Event row to inspect.

    Returns
    -------
    tuple[str, str] or None
        Date label and local time, or None when the row is not pre-match.

    Note
    ----
    A row is only trusted when it is not marked in play, carries a kickoff
    stamp, and renders a civil date-or-day label with a clock time. Rows that
    show a bare countdown are skipped rather than dated by guesswork.
    """
    if IN_PLAY_CLASS in event.get("class", ()):
        return None
    kickoff = event.select_one(KICKOFF_SELECTOR)
    if kickoff is None or not _clean_text(kickoff.get(KICKOFF_ATTRIBUTE)):
        return None
    label = _clean_text(kickoff.get_text())
    for pattern in (KICKOFF_LABEL_PATTERN, KICKOFF_DAY_PATTERN):
        match = pattern.match(label)
        if match:
            return match.group("label").strip(), match.group("time")
    return None


def _market_code(market: Tag) -> str:
    """
    Read the provider template code from a market element.

    Parameters
    ----------
    market : bs4.element.Tag
        Market element to inspect.

    Returns
    -------
    str
        Trailing id segment, or an empty string when the element carries no id.
    """
    return _clean_text(market.get(MARKET_ID_ATTRIBUTE)).rsplit(ID_SEPARATOR, 1)[-1]


def _parse_price(raw: str) -> Decimal | None:
    """
    Convert one provider price into decimal odds.

    Parameters
    ----------
    raw : str
        Trimmed price text.

    Returns
    -------
    Decimal or None
        Decimal odds greater than one, or None when the price is unusable.

    Note
    ----
    Only the format is judged here: whether a market is complete is decided by
    the caller, which knows how many selections it expects.
    """
    if not raw or UNAVAILABLE_PRICE_PATTERN.match(raw):
        return None
    try:
        odds = Decimal(raw)
    except InvalidOperation:
        return None
    if not odds.is_finite() or odds <= 1:
        return None
    return odds


def _selection_price(market: Tag, selection: str) -> Decimal | None:
    """
    Read the price the market offers for one outcome.

    Parameters
    ----------
    market : bs4.element.Tag
        Market element to read.
    selection : str
        Stable selection identifier, which is the trailing id segment of the
        matching selection element.

    Returns
    -------
    Decimal or None
        Decimal odds for the outcome, or None when it is missing or unusable.
    """
    suffix = f"{ID_SEPARATOR}{selection}"
    for node in market.select(SELECTION_SELECTOR):
        if _clean_text(node.get(SELECTION_ID_ATTRIBUTE)).endswith(suffix):
            price = node.select_one(PRICE_SELECTOR)
            return _parse_price(_clean_text(price.get_text()) if price else "")
    return None


def _selection_prices(
    market: Tag,
    selections: tuple[tuple[str, str], ...],
) -> list[Decimal] | None:
    """
    Read one price per expected outcome of a result market.

    Parameters
    ----------
    market : bs4.element.Tag
        Market element to read.
    selections : tuple[tuple[str, str], ...]
        Selection identifiers the market must offer.

    Returns
    -------
    list[Decimal] or None
        Decimal odds in selection order, or None when any outcome is unpriced.

    Note
    ----
    A market the provider does not fully offer would misalign a price with the
    wrong outcome, so it is dropped instead of quoted in part.
    """
    prices = [_selection_price(market, selection) for selection, _ in selections]
    if any(price is None for price in prices):
        return None
    return [price for price in prices if price is not None]


def _result_selections(
    event: Tag,
) -> list[tuple[str, tuple[tuple[str, str], ...], list[Decimal]]]:
    """
    Read the priced result markets of an event row.

    Parameters
    ----------
    event : bs4.element.Tag
        Event row to read.

    Returns
    -------
    list[tuple[str, tuple[tuple[str, str], ...], list[Decimal]]]
        Market identifier, its selections, and one price per selection, in row
        order, with at most one entry for the three-way result and one for the
        two-way result.

    Note
    ----
    When several complete markets of the same kind qualify, the first one of the
    row wins.
    """
    results: dict[str, tuple[str, tuple[tuple[str, str], ...], list[Decimal]]] = {}
    for market in event.select(MARKET_SELECTOR):
        shape = RESULT_MARKET_BY_CODE.get(_market_code(market))
        if shape is None or shape[0] in results:
            continue
        market_name, selections = shape
        prices = _selection_prices(market, selections)
        if prices is not None:
            results[market_name] = (market_name, selections, prices)
    return list(results.values())


def _selection_name(selection: str, label: str, context: EventContext) -> str:
    """
    Name one selection the way a reader expects to see it.

    Parameters
    ----------
    selection : str
        Stable selection identifier.
    label : str
        Provider label used when the selection is not a participant.
    context : EventContext
        Shared event fields holding the participant names.

    Returns
    -------
    str
        Participant name for a home or away selection, otherwise the label.

    Note
    ----
    A draw has no participant, so it keeps the provider label instead of a name.
    """
    if selection == "home":
        return context.home_team
    if selection == "away":
        return context.away_team
    return label


def _event_context(
    event: Tag,
    *,
    sport: str,
    source_url: str,
    captured_at: datetime,
    raw_file: str,
) -> EventContext | None:
    """
    Read the fields every market of an event shares.

    Parameters
    ----------
    event : bs4.element.Tag
        Event row to read.
    sport : str
        Normalized sport identifier.
    source_url : str
        URL the event was captured from.
    captured_at : datetime
        UTC capture timestamp.
    raw_file : str
        Source capture path.

    Returns
    -------
    EventContext or None
        Shared event fields, or None when the row is not a pre-match event.

    Raises
    ------
    BetssonParseError
        If the row names a number of participants other than two, or a
        participant name is blank.
    """
    label = _kickoff_labels(event)
    if label is None:
        return None
    participants = _participant_names(event)
    if participants is None:
        return None
    date_label, event_time = label
    home, away = participants
    competition = _clean_text(_first_text(event.select_one(COMPETITION_SELECTOR)))
    link = event.select_one(ROW_LINK_SELECTOR)
    return EventContext(
        sport=sport,
        competition=competition,
        event_name=f"{home} v {away}",
        home_team=home,
        away_team=away,
        date_label=date_label,
        event_time=event_time,
        source_url=source_url,
        captured_at=captured_at,
        raw_file=raw_file,
        event_url=event_page_url(source_url, link.get("href") if link else None),
    )


def _participant_names(event: Tag) -> tuple[str, str] | None:
    """
    Read the two participant names of an event row.

    Parameters
    ----------
    event : bs4.element.Tag
        Event row to read.

    Returns
    -------
    tuple[str, str] or None
        Home and away participant names, or None when the row names none.

    Raises
    ------
    BetssonParseError
        If the row names a number of participants other than two, or a
        participant name is blank.
    """
    participants = [_clean_text(node.get_text()) for node in event.select(PARTICIPANT_SELECTOR)]
    if not participants:
        return None
    if len(participants) != 2:
        raise BetssonParseError(f"Expected two participants; got {len(participants)}")
    home, away = participants
    if not home or not away:
        raise BetssonParseError("An event contains an empty participant name")
    return home, away


def _first_text(node: Tag | None) -> str:
    """
    Read the text of an optional element.

    Parameters
    ----------
    node : bs4.element.Tag or None
        Element to read.

    Returns
    -------
    str
        Trimmed element text, or an empty string when the element is absent.
    """
    return _clean_text(node.get_text()) if node is not None else ""


def _build_quotes(
    context: EventContext,
    market: str,
    selections: tuple[tuple[str, str], ...],
    prices: list[Decimal],
) -> list[Quote]:
    """
    Turn priced selections into normalized quotes.

    Parameters
    ----------
    context : EventContext
        Shared event fields.
    market : str
        Normalized market identifier.
    selections : tuple[tuple[str, str], ...]
        Selection identifiers with the label to use when there is no team.
    prices : list[Decimal]
        Decimal odds in selection order.

    Returns
    -------
    list[Quote]
        One quote per priced selection.

    Note
    ----
    The provider labels a draw ``Empate``, which is the label kept for it.
    """
    return [
        Quote(
            provider=PROVIDER,
            sport=context.sport,
            competition=context.competition,
            event_name=context.event_name,
            home_team=context.home_team,
            away_team=context.away_team,
            event_date_label=context.date_label,
            event_time_local=context.event_time,
            market=market,
            selection=selection,
            selection_name=_selection_name(selection, label, context),
            odds_decimal=odds,
            in_play=False,
            source_url=context.source_url,
            captured_at=context.captured_at,
            raw_file=context.raw_file,
            event_url=context.event_url,
        )
        for (selection, label), odds in zip(selections, prices, strict=True)
    ]


def _event_quotes(
    event: Tag,
    *,
    sport: str,
    source_url: str,
    captured_at: datetime,
    raw_file: str,
) -> list[Quote]:
    """
    Extract the result-market quotes of one event row.

    Parameters
    ----------
    event : bs4.element.Tag
        Event row to parse.
    sport : str
        Normalized sport identifier.
    source_url : str
        URL the event was captured from.
    captured_at : datetime
        UTC capture timestamp.
    raw_file : str
        Source capture path.

    Returns
    -------
    list[Quote]
        Quotes for the event's result markets, empty when it has none.

    Raises
    ------
    BetssonParseError
        If the row does not name exactly two participants.
    """
    context = _event_context(
        event,
        sport=sport,
        source_url=source_url,
        captured_at=captured_at,
        raw_file=raw_file,
    )
    if context is None:
        return []
    return [
        quote
        for market_name, selections, prices in _result_selections(event)
        for quote in _build_quotes(context, market_name, selections, prices)
    ]


def _group_quotes(
    wrapper: Tag,
    *,
    captured_at: datetime,
    raw_file: str,
    default_source: str,
) -> list[Quote]:
    """
    Extract every result-market quote of one captured group.

    Parameters
    ----------
    wrapper : bs4.element.Tag
        Captured group wrapper.
    captured_at : datetime
        UTC capture timestamp.
    raw_file : str
        Source capture path.
    default_source : str
        URL to record when the capture did not record one.

    Returns
    -------
    list[Quote]
        Quotes for every pre-match event in the group, empty when its sport is
        not one the project is interested in.

    Raises
    ------
    BetssonParseError
        If a row does not name exactly two participants.
    """
    sport = resolve_sport(_clean_text(wrapper.get(SPORT_ATTRIBUTE)))
    if not is_sport_of_interest(sport):
        return []
    source_url = _clean_text(wrapper.get(SOURCE_ATTRIBUTE)) or default_source
    quotes: list[Quote] = []
    for event in wrapper.select(EVENT_SELECTOR):
        quotes.extend(
            _event_quotes(
                event,
                sport=sport,
                source_url=source_url,
                captured_at=captured_at,
                raw_file=raw_file,
            )
        )
    return quotes


def parse_captured_events(
    html: str,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str = "",
) -> list[Quote]:
    """
    Extract result markets from a captured Betsson page.

    Parameters
    ----------
    html : str
        Flattened Betsson HTML produced by a capture.
    source_url : str
        URL associated with the capture.
    captured_at : datetime
        UTC capture timestamp.
    raw_file : str
        Source capture path.

    Returns
    -------
    list[Quote]
        Deduplicated normalized result-market quotes.

    Raises
    ------
    BetssonParseError
        If no trustworthy quotes can be extracted or a malformed event is
        present.

    Note
    ----
    Only groups written by a capture are read, so extra markup in a saved page
    cannot invent quotes.
    """
    soup = BeautifulSoup(html, "html.parser")
    quotes: list[Quote] = []
    for wrapper in soup.select(GROUP_SELECTOR):
        quotes.extend(
            _group_quotes(
                wrapper,
                captured_at=captured_at,
                raw_file=raw_file,
                default_source=source_url,
            )
        )
    if not quotes:
        raise BetssonParseError(
            "No result-market quotes found. The capture may be empty, contain "
            "only in-play events or sports out of scope, or use markets this "
            "parser does not model."
        )
    return _deduplicate(quotes)


def _deduplicate(quotes: list[Quote]) -> list[Quote]:
    """
    Drop repeats caused by one event appearing in several captured groups.

    Parameters
    ----------
    quotes : list[Quote]
        Quotes to filter.

    Returns
    -------
    list[Quote]
        Quotes kept in capture order, one per sport, event, market, selection.
    """
    seen: set[tuple[str, str, str, str]] = set()
    unique: list[Quote] = []
    for quote in quotes:
        key = (quote.sport, quote.event_name, quote.market, quote.selection)
        if key in seen:
            continue
        seen.add(key)
        unique.append(quote)
    return unique


def quotes_to_dicts(quotes: list[Quote]) -> list[dict[str, Any]]:
    """
    Convert normalized quotes to dictionaries.

    Parameters
    ----------
    quotes : list[Quote]
        Quotes to convert.

    Returns
    -------
    list[dict[str, Any]]
        JSON/CSV-safe quote dictionaries.
    """
    return [quote.to_dict() for quote in quotes]


Parser = Callable[..., list[Quote]]


def parse_and_store(
    html: str,
    *,
    parser: Parser,
    data_dir: Path,
    output_format: str,
    source_url: str,
    captured_at: datetime,
    raw_file: str,
    error_hint: str = "",
) -> tuple[list[Quote], Path]:
    """
    Parse HTML into quotes and append them to storage.

    Parameters
    ----------
    html : str
        Flattened provider HTML.
    parser : Parser
        Captured-page parser callable.
    data_dir : Path
        Root directory for normalized quote storage.
    output_format : str
        Quote storage format.
    source_url : str
        URL associated with the capture.
    captured_at : datetime
        UTC capture timestamp.
    raw_file : str
        Source capture path.
    error_hint : str
        Additional context included in parser errors.

    Returns
    -------
    tuple[list[Quote], Path]
        Parsed quotes and the normalized quote output path.

    Raises
    ------
    BetssonError
        If the parser rejects the page.
    """
    try:
        quotes = parser(
            html,
            source_url=source_url,
            captured_at=captured_at,
            raw_file=raw_file,
        )
    except BetssonParseError as exc:
        suffix = f" {error_hint}" if error_hint else ""
        raise BetssonError(f"{exc}{suffix}") from exc
    quotes_path = append_quotes(data_dir, quotes, captured_at, output_format)
    return quotes, quotes_path

