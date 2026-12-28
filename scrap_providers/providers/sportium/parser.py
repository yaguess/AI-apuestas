"""Parse Sportium event cards into normalized result-market quotes.

Sportium renders its sportsbook client-side, so a capture holds the DOM the
widget produced rather than a server-rendered coupon. Every event shares one
card shape, and the market is identified by the CSS class the widget puts on it:

======================  ==============  ========
Class suffix            Market          Prices
======================  ==============  ========
``ta-MarketType-MRES``  ``1X2``         3
``ta-MarketType-HTOH``  ``moneyline``   2
``ta-MarketType-FHOT``  ``moneyline``   2
======================  ==============  ========

Spread, total, and double-chance cards are skipped: they either carry a line
value the schema does not model, or they are not a result market.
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
from .errors import SportiumError, SportiumParseError
from .storage import PROVIDER, append_quotes

# What: Attribute marking one captured sportium event group.
# Business rule: The parser only reads groups a capture produced, so unrelated
# markup in a saved page cannot invent quotes.
# Format: Bare HTML attribute name.
GROUP_ATTRIBUTE = "data-sportium-group"

# What: Attribute naming the sport a captured group belongs to.
# Business rule: Sportium identifies a sport by route slug, which the capture
# records so the parser can normalize it without re-deriving the page URL.
# Format: Bare HTML attribute name.
SPORT_ATTRIBUTE = "data-sportium-sport"

# What: Attribute naming the page a captured group came from.
# Business rule: Quotes must record where they were observed, which can differ
# from the URL passed to the parser.
# Format: Bare HTML attribute name.
SOURCE_ATTRIBUTE = "data-sportium-source"

# What: Attribute carrying the competition the capture already resolved.
# Business rule: Competition pages group events without naming the competition
# in the header, so the capture supplies it as a fallback.
# Format: Bare HTML attribute name.
COMPETITION_ATTRIBUTE = "data-sportium-competition"

# What: CSS selector for a captured event group wrapper.
# Business rule: Only wrapper groups are parsed.
# Format: CSS attribute selector.
GROUP_SELECTOR = f"[{GROUP_ATTRIBUTE}]"

# What: CSS selector for one event card.
# Business rule: Sportium tags every event card with this test id.
# Format: CSS attribute selector.
EVENT_SELECTOR = '[data-testid="ta-EventListItem"]'

# What: CSS selector for the competition name inside a group header.
# Business rule: The header separates the competition name from the market
# column labels, so this element is the only reliable competition source.
# Format: CSS attribute selector.
COMPETITION_SELECTOR = '[data-testid="ta-headerTypeAndClassContainer"]'

# What: CSS selector for one participant name.
# Business rule: A result market needs exactly two named participants.
# Format: CSS attribute selector.
PARTICIPANT_SELECTOR = '[data-testid="ta-ParticipantItem-participantName"]'

# What: CSS selector matching any market card.
# Business rule: Market identity comes from the class suffix on these elements.
# Format: CSS attribute-prefix selector.
MARKET_SELECTOR = '[data-testid^="ta-Market-"]'

# What: CSS selector matching one market selection button.
# Business rule: A market's shape is its number of selection buttons.
# Format: CSS attribute-prefix selector.
SELECTION_SELECTOR = '[data-testid^="ta-SelectionButtonView-"]'

# What: CSS selector for the price inside a selection button.
# Business rule: Decimal odds are read from this element, not from the button
# label, which also carries handicap text.
# Format: CSS attribute selector.
PRICE_SELECTOR = '[data-testid="ta-price_text"]'

# What: Prefix of the class that names a market type.
# Business rule: The suffix after this prefix is the market code the parser
# switches on.
# Format: CSS class-name prefix.
MARKET_TYPE_PREFIX = "ta-MarketType-"

# What: CSS selector for the line value of a lined selection.
# Business rule: A market showing a line is a handicap or total, so this element
# is what distinguishes a real result from a spread.
# Format: CSS attribute selector.
LINE_SELECTOR = '[data-testid="ta-infoTextHandicap"]'

# What: Market codes that represent a match result.
# Business rule: Sportium labels the result differently per sport family, and
# only these describe a two- or three-way result. ``FHOT`` is deliberately
# absent: it carries a handicap line, so it is not a result.
# Format: Ordered tuple of provider market codes.
RESULT_MARKET_TYPES = ("MRES", "HTOH", "H2HT", "STWT", "HHTT")

# What: Pattern of a pre-match kickoff label.
# Business rule: Pre-match cards start with a date and time; in-play cards show
# a period, and those are out of scope.
# Format: Regular expression with named groups label and time.
DATE_LABEL_PATTERN = re.compile(r"^(?P<label>[^,]+),\s*(?P<time>\d{1,2}:\d{2})$")

# What: Pattern of a provider value that cannot be used as a price.
# Business rule: Sportium prints a dash for a selection it is not offering, and
# that selection must not become a quote.
# Format: Regular expression matched against the trimmed price text.
UNAVAILABLE_PRICE_PATTERN = re.compile(r"^[-\u2013\u2014]+$")

# What: Sports whose only accepted result market is the three-way one.
# Business rule: A match of these sports can end in a draw, so a two-way card is
# a draw-no-bet or a qualification price, not the match result. Every other sport
# may price the three-way result, the two-way winner, or both.
# Format: Frozenset of normalized sport identifiers.
THREE_WAY_RESULT_SPORTS = frozenset({"football", "futsal", "handball", "esports_football"})

# What: Market codes whose header prints a line value beside each selection.
# Business rule: A handicap or total needs a line the schema does not model, so
# any market rendering one is not a result market however many selections it has.
# Format: Ordered tuple of provider market codes to reject.
LINED_MARKET_TYPES = ("HCTG", "FHOT", "FTPO", "OUTG", "FTGO")

# What: Sportium route slug to normalized sport identifier.
# Business rule: Route slugs are stable, provider-independent sources of the
# sport, so every sportium quote is attributed the way another provider would
# attribute it.
# Format: Dict of lowercase route slug to lowercase sport identifier.
SPORT_BY_SLUG = {
    "soccer": "football",
    "futsal": "futsal",
    "tennis": "tennis",
    "table_tennis": "table_tennis",
    "basketball": "basketball",
    "handball": "handball",
    "volleyball": "volleyball",
    "ice_hockey": "ice_hockey",
    "baseball": "baseball",
    "american_football": "american_football",
    "rugby_union": "rugby_union",
    "snooker": "snooker",
    "darts": "darts",
    "boxing": "boxing",
    "martial_arts": "mma",
    "cycling": "cycling",
    "golf": "golf",
    "horse_racing": "horse_racing",
    "greyhound_racing": "greyhound_racing",
    "esports": "esports",
}


class EventContext(NamedTuple):
    """
    Everything about one event that its markets share.

    Parameters
    ----------
    sport : str
        Normalized sport identifier.
    competition : str
        Competition name from the group header or the capture.
    event_name : str
        Display name of the event.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.
    date_label : str
        Provider date label, such as ``26 dic``.
    event_time : str
        Provider local kickoff time, such as ``13:30``.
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
    Map a Sportium route slug to a stable sport identifier.

    Parameters
    ----------
    slug : str
        Route slug, such as ``table_tennis``.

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
    return "-".join(part for part in name.replace("/", " ").split() if part) or "unknown"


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
    return " ".join((value or "").split())


def _find_date_label(event: Tag) -> tuple[str, str] | None:
    """
    Read the kickoff label from a pre-match event card.

    Parameters
    ----------
    event : bs4.element.Tag
        Event card to inspect.

    Returns
    -------
    tuple[str, str] or None
        Date label and local time, or None when the card is not pre-match.

    Note
    ----
    The label lives in an untagged leaf element, so leaves are scanned instead
    of a class name that would break whenever the widget restyles.
    """
    for node in event.find_all(True):
        if node.find(True):
            continue
        match = DATE_LABEL_PATTERN.match(_clean_text(node.get_text()))
        if match:
            return match.group("label"), match.group("time")
    return None


def _market_type(market: Tag) -> str:
    """
    Read the provider market code from a market card.

    Parameters
    ----------
    market : bs4.element.Tag
        Market card to inspect.

    Returns
    -------
    str
        Market code, or an empty string when the card carries none.
    """
    for name in market.get("class", ()):
        if name.startswith(MARKET_TYPE_PREFIX):
            return name[len(MARKET_TYPE_PREFIX) :]
    return ""


def _markets_by_type(event: Tag) -> dict[str, Tag]:
    """
    Index an event's markets by provider market code.

    Parameters
    ----------
    event : bs4.element.Tag
        Event card to inspect.

    Returns
    -------
    dict[str, Tag]
        First market found for each market code, in document order.
    """
    markets: dict[str, Tag] = {}
    for market in event.select(MARKET_SELECTOR):
        markets.setdefault(_market_type(market), market)
    return markets


def _is_lined_market(market: Tag) -> bool:
    """
    Tell whether a market prints a line value beside its selections.

    Parameters
    ----------
    market : bs4.element.Tag
        Market card to inspect.

    Returns
    -------
    bool
        True when the market carries a market code or a rendered line that marks
        it as a handicap or total.
    """
    return _market_type(market) in LINED_MARKET_TYPES or bool(market.select(LINE_SELECTOR))


def _result_markets(event: Tag, sport: str) -> list[Tag]:
    """
    Pick the result markets from an event card.

    Parameters
    ----------
    event : bs4.element.Tag
        Event card to inspect.
    sport : str
        Normalized sport identifier, which decides the shapes accepted.

    Returns
    -------
    list[Tag]
        First three-way and first two-way result card, empty when the event
        exposes no result market.

    Note
    ----
    A recognized code is not enough: a basketball coupon lists ``FHOT`` before
    ``H2HT``, and taking the first match would publish a handicap as the
    moneyline, so a card carrying a line is never a result. A two-way card is
    also rejected in a sport whose result is always three-way.
    """
    markets = _markets_by_type(event)
    results: dict[str, Tag] = {}
    for code in RESULT_MARKET_TYPES:
        market = markets.get(code)
        if market is None or _is_lined_market(market):
            continue
        shape = _market_shape(market)
        if shape is None or (shape[0] == MARKET_MONEYLINE and _is_three_way_sport(sport)):
            continue
        results.setdefault(shape[0], market)
    return list(results.values())


def _is_three_way_sport(sport: str) -> bool:
    """
    Tell whether a sport's only result market has three outcomes.

    Parameters
    ----------
    sport : str
        Normalized sport identifier.

    Returns
    -------
    bool
        True when the sport settles only on home, draw, and away.
    """
    return sport in THREE_WAY_RESULT_SPORTS


def _market_shape(market: Tag) -> tuple[str, tuple[tuple[str, str], ...]] | None:
    """
    Classify a result market by the number of priced selections it renders.

    Parameters
    ----------
    market : bs4.element.Tag
        Result market card to classify.

    Returns
    -------
    tuple[str, tuple[tuple[str, str], ...]] or None
        Market identifier and selection mapping, or None for other shapes.

    Note
    ----
    Three selections mean home, draw, away; two mean a head-to-head result.
    """
    count = len(market.select(SELECTION_SELECTOR))
    if count == len(SELECTIONS_1X2):
        return MARKET_1X2, SELECTIONS_1X2
    if count == len(SELECTIONS_2WAY):
        return MARKET_MONEYLINE, SELECTIONS_2WAY
    return None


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


def _selection_prices(market: Tag) -> list[Decimal]:
    """
    Read the usable prices from a market card.

    Parameters
    ----------
    market : bs4.element.Tag
        Market card to read.

    Returns
    -------
    list[Decimal]
        Decimal odds in selection order, skipping selections with no price.

    Note
    ----
    A dash means the provider is not offering that selection, and an
    out-of-range price means the markup moved under us; both are dropped so the
    caller can compare the remaining count with the market shape.
    """
    prices: list[Decimal] = []
    for selection in market.select(SELECTION_SELECTOR):
        node = selection.select_one(PRICE_SELECTOR)
        if node is None:
            continue
        price = _parse_price(_clean_text(node.get_text()))
        if price is not None:
            prices.append(price)
    return prices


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
    competition: str,
    source_url: str,
    captured_at: datetime,
    raw_file: str,
) -> EventContext | None:
    """
    Read the fields every market of an event shares.

    Parameters
    ----------
    event : bs4.element.Tag
        Event card to read.
    sport : str
        Normalized sport identifier.
    competition : str
        Competition the event belongs to.
    source_url : str
        URL the event was captured from.
    captured_at : datetime
        UTC capture timestamp.
    raw_file : str
        Source capture path.

    Returns
    -------
    EventContext or None
        Shared event fields, or None when the card is not a pre-match event.

    Raises
    ------
    SportiumParseError
        If the card does not name exactly two participants.
    """
    label = _find_date_label(event)
    if label is None:
        return None
    date_label, event_time = label
    participants = [_clean_text(node.get_text()) for node in event.select(PARTICIPANT_SELECTOR)]
    if len(participants) != 2:
        raise SportiumParseError(f"Expected two participants; got {len(participants)}")
    home, away = participants
    if not home or not away:
        raise SportiumParseError("An event contains an empty participant name")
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


def _result_selections(
    event: Tag,
    sport: str,
) -> list[tuple[str, tuple[tuple[str, str], ...], list[Decimal]]]:
    """
    Read the priced result markets of an event card.

    Parameters
    ----------
    event : bs4.element.Tag
        Event card to read.
    sport : str
        Normalized sport identifier, which decides the shapes accepted.

    Returns
    -------
    list[tuple[str, tuple[tuple[str, str], ...], list[Decimal]]]
        Market identifier, its selections, and one price per selection, at most
        once per market and empty when the event has no complete result market.

    Note
    ----
    A market is complete when the number of usable prices matches the number of
    selections it renders; anything else would misalign price with selection.
    """
    results: list[tuple[str, tuple[tuple[str, str], ...], list[Decimal]]] = []
    for market in _result_markets(event, sport):
        shape = _market_shape(market)
        if shape is None:
            continue
        market_name, selections = shape
        prices = _selection_prices(market)
        if len(prices) == len(selections):
            results.append((market_name, selections, prices))
    return results


def _event_quotes(
    event: Tag,
    *,
    sport: str,
    competition: str,
    source_url: str,
    captured_at: datetime,
    raw_file: str,
) -> list[Quote]:
    """
    Extract the result-market quotes of one event card.

    Parameters
    ----------
    event : bs4.element.Tag
        Event card to parse.
    sport : str
        Normalized sport identifier.
    competition : str
        Competition the event belongs to.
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
    SportiumParseError
        If the card does not name exactly two participants.
    """
    context = _event_context(
        event,
        sport=sport,
        competition=competition,
        source_url=source_url,
        captured_at=captured_at,
        raw_file=raw_file,
    )
    if context is None:
        return []
    quotes: list[Quote] = []
    for market_name, selections, prices in _result_selections(event, sport):
        quotes.extend(_build_quotes(context, market_name, selections, prices))
    return quotes


def _group_competition(wrapper: Tag) -> str:
    """
    Read the competition name a captured group carries.

    Parameters
    ----------
    wrapper : bs4.element.Tag
        Captured group wrapper.

    Returns
    -------
    str
        Competition from the group header, else from the capture, else empty.

    Note
    ----
    Competition pages load a header that only lists market columns, so the name
    the capture recorded is used whenever the header does not name one.
    """
    header = wrapper.select_one(COMPETITION_SELECTOR)
    if header is not None:
        name = _clean_text(header.get_text())
        if name:
            return name
    return _clean_text(wrapper.get(COMPETITION_ATTRIBUTE))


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
        out of scope.

    Raises
    ------
    SportiumParseError
        If a card does not name exactly two participants.
    """
    sport = resolve_sport(_clean_text(wrapper.get(SPORT_ATTRIBUTE)))
    if not is_sport_of_interest(sport):
        return []
    competition = _group_competition(wrapper)
    source_url = _clean_text(wrapper.get(SOURCE_ATTRIBUTE)) or default_source
    quotes: list[Quote] = []
    for event in wrapper.select(EVENT_SELECTOR):
        quotes.extend(
            _event_quotes(
                event,
                sport=sport,
                competition=competition,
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
    Extract result markets from a captured Sportium page.

    Parameters
    ----------
    html : str
        Rendered Sportium HTML produced by a capture.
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
    SportiumParseError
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
        raise SportiumParseError(
            "No result-market quotes found. The capture may be empty, contain "
            "only in-play events, or use markets this parser does not model."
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
        Rendered provider HTML.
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
    SportiumError
        If the parser rejects the page.
    """
    try:
        quotes = parser(
            html,
            source_url=source_url,
            captured_at=captured_at,
            raw_file=raw_file,
        )
    except SportiumParseError as exc:
        suffix = f" {error_hint}" if error_hint else ""
        raise SportiumError(f"{exc}{suffix}") from exc
    quotes_path = append_quotes(data_dir, quotes, captured_at, output_format)
    return quotes, quotes_path
