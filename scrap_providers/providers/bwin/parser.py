"""Parse captured Bwin event groups into normalized result-market quotes.

Bwin renders its sportsbook as an Angular grid, so a capture holds the DOM the
grid produced rather than a server-rendered coupon. The grid is a tree of custom
elements, and each event row is priced by option groups that mirror the market
columns of its competition group:

=========================  =========================================
Element                    Role
=========================  =========================================
``ms-event-group``         One competition, with its name and columns
``ms-column-header``       One market column, one label per selection
``ms-event``               One event row of a standard grid
``ms-six-pack-event``      One event row whose columns are named markets
``ms-option-group``        One market column of an event row
``ms-option``              One selection, priced by ``ms-font-resizer``
=========================  =========================================

Only two shapes are read as a result market: a column whose labels are exactly
the result selections of a three-way (``1``, ``X``, ``2``) or two-way (``1``,
``2``) market, and a six-pack column the grid names ``money line``. Handicap,
total, and double-chance columns carry a line value or different labels and are
skipped, as is every event that has already started.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, NamedTuple
from urllib.parse import unquote

from bs4 import BeautifulSoup, Tag

from ...common_functions.constants import (
    MARKET_1X2,
    MARKET_MONEYLINE,
    SELECTIONS_1X2,
    SELECTIONS_2WAY,
)
from ...common_functions.models import Quote
from ...common_functions.sports import is_sport_of_interest
from .errors import BwinError, BwinParseError
from .storage import PROVIDER, append_quotes

# What: Attribute marking one captured Bwin event group.
# Business rule: The parser only reads groups a capture produced, so unrelated
# markup in a saved page cannot invent quotes.
# Format: Bare HTML attribute name.
GROUP_ATTRIBUTE = "data-bwin-group"

# What: Attribute naming the sport a captured group belongs to.
# Business rule: Bwin route names name the sport, which the capture records so
# the parser can normalize it without re-deriving the page URL.
# Format: Bare HTML attribute name.
SPORT_ATTRIBUTE = "data-bwin-sport"

# What: Attribute naming the page a captured group came from.
# Business rule: Quotes must record where they were observed, which can differ
# from the URL passed to the parser.
# Format: Bare HTML attribute name.
SOURCE_ATTRIBUTE = "data-bwin-source"

# What: Attribute carrying the competition the capture resolved.
# Business rule: Widget grids group events without naming a competition in a
# header, so the capture supplies it as a fallback.
# Format: Bare HTML attribute name.
COMPETITION_ATTRIBUTE = "data-bwin-competition"

# What: Attribute carrying the market titles of a captured group's columns.
# Business rule: Bwin labels a match winner and a set winner with the same "1"
# and "2" headers, so the title its grid header rendered is the only signal that
# tells the result market from the derived one.
# Format: Bare HTML attribute name.
MARKETS_ATTRIBUTE = "data-bwin-markets"

# What: Separator between the market titles carried by one capture attribute.
# Business rule: The capture writes every column title into a single attribute,
# which the parser splits back into one title per column.
# Format: Single character that no Bwin market name contains.
MARKET_TITLE_SEPARATOR = "|"

# What: CSS selector for a captured event group wrapper.
# Business rule: Only marked groups are parsed.
# Format: CSS attribute selector.
GROUP_SELECTOR = f"[{GROUP_ATTRIBUTE}]"

# What: Custom element name of an event row in a standard market grid.
# Use case: Identifies rows whose market columns print one label per selection.
# Format: Tag name without angle brackets.
GRID_EVENT_TAG = "ms-event"

# What: Custom element name of an event row in a six-pack market grid.
# Use case: Identifies rows whose columns are named by the market they price
# instead of by their selections.
# Format: Tag name without angle brackets.
SIX_PACK_EVENT_TAG = "ms-six-pack-event"

# What: CSS selector matching one event row of either grid layout.
# Business rule: Both row shapes expose the same result markets, so both are
# parsed and only the column pairing differs.
# Format: CSS element selector list.
EVENT_SELECTOR = f"{GRID_EVENT_TAG}, {SIX_PACK_EVENT_TAG}"

# What: CSS selector for the competition name inside a group header.
# Business rule: The header separates the competition name from the market
# column labels, so this element is the only reliable competition source.
# Format: CSS class selector.
COMPETITION_SELECTOR = ".cgd-title"

# What: CSS selector for one market column of a captured group.
# Business rule: A column's labels decide whether it prices a result market.
# Format: CSS element selector.
MARKET_COLUMN_SELECTOR = "ms-column-header"

# What: CSS selector for one label of a market column.
# Business rule: The labels are the selections a column prices, in order.
# Format: CSS class selector.
MARKET_LABEL_SELECTOR = ".ch-header"

# What: CSS selector for one participant name.
# Business rule: A result market needs exactly two named participants.
# Format: CSS descendant selector.
PARTICIPANT_SELECTOR = ".participant-container .participant"

# What: CSS selector matching one market column of an event row.
# Business rule: Market identity and shape come from these groups.
# Format: CSS element selector.
OPTION_GROUP_SELECTOR = "ms-option-group"

# What: CSS selector matching one selection of a market column.
# Business rule: A market's shape is its number of selection elements.
# Format: CSS element selector.
OPTION_SELECTOR = "ms-option"

# What: CSS selector for the price inside a selection.
# Business rule: Decimal odds are read from this element and never from the
# option label, which also carries handicap text.
# Format: CSS element selector.
PRICE_SELECTOR = "ms-font-resizer"

# What: CSS selector matching a line value attached to a market or selection.
# Business rule: Handicap and total columns print the line beside every price,
# and the quote schema does not model it, so such a column is refused.
# Format: CSS class selector list.
LINE_ATTRIBUTE_SELECTOR = ".og-attribute, .ob-attribute"

# What: CSS selector for the kickoff label of an event that has not started.
# Business rule: A row without this element is in play, and in-play events are
# out of scope.
# Format: CSS element selector.
PREMATCH_TIMER_SELECTOR = "ms-prematch-timer"

# What: Pattern of a sport route's numeric suffix.
# Business rule: Bwin appends the sport identifier to its route name, and that
# identifier changes with the sport list, so it is dropped before lookup.
# Format: Regular expression matched at the end of a route segment.
SPORT_ROUTE_SUFFIX_PATTERN = re.compile(r"-\d+$")

# What: Pattern of a kickoff label that names a clock time.
# Business rule: Bwin prints either a dated label such as ``Hoy / 19:00`` or a
# countdown such as ``Comienza en 58 min``; only the first names the local
# kickoff time.
# Format: Regular expression with named groups label and time.
KICKOFF_LABEL_PATTERN = re.compile(r"^(?P<label>.+?)\s*/\s*(?P<time>\d{1,2}:\d{2})$")

# What: Pattern of a provider value that cannot be used as a price.
# Business rule: Bwin prints a dash for a selection it is not offering, and that
# selection must not become a quote.
# Format: Regular expression matched against the trimmed price text.
UNAVAILABLE_PRICE_PATTERN = re.compile(r"^[-\u2013\u2014]+$")

# What: Bwin route sport name to normalized sport identifier.
# Business rule: Route names are stable Spanish sport names, so every Bwin quote
# is attributed the way another provider would attribute it.
# Format: Dict of lowercase accent-free route name to sport identifier, with
# words hyphenated exactly as Bwin writes them in the route.
SPORT_BY_ROUTE = {
    "futbol": "football",
    "futbol-sala": "futsal",
    "baloncesto": "basketball",
    "tenis": "tennis",
    "tenis-de-mesa": "table_tennis",
    "balonmano": "handball",
    "voleibol": "volleyball",
    "hockey-sobre-hielo": "ice_hockey",
    "beisbol": "baseball",
    "futbol-americano": "american_football",
    "rugby-union": "rugby_union",
    "rugby-league": "rugby_league",
    "deportes-de-combate": "combat_sports",
    "dardos": "darts",
    "boxeo": "boxing",
    "golf": "golf",
    "ciclismo": "cycling",
    "snooker": "snooker",
    "bandy": "bandy",
    "floorball": "floorball",
    "waterpolo": "water_polo",
    "ajedrez": "chess",
    "biatlon": "biathlon",
    "salto-de-esqui": "ski_jumping",
    "esqui-alpino": "alpine_skiing",
    "esqui-de-fondo": "cross_country_skiing",
    "nascar": "nascar",
    "formula-1": "formula_1",
    "politica": "politics",
    "esports": "esports",
    "esoccer": "esports",
    "cs2": "esports",
    "dota-2": "esports",
    "league-of-legends": "esports",
}

# What: Result market each set of market column labels identifies.
# Business rule: A column is a result market only when its labels are exactly
# these, so a double-chance or both-teams-to-score column never becomes a quote.
# Format: Dict of normalized label tuple to market and its selections.
RESULT_MARKETS_BY_LABELS = {
    tuple(label.casefold() for _, label in SELECTIONS_1X2): (MARKET_1X2, SELECTIONS_1X2),
    tuple(label.casefold() for _, label in SELECTIONS_2WAY): (MARKET_MONEYLINE, SELECTIONS_2WAY),
}

# What: Result market named by a six-pack market column label.
# Business rule: The six-pack grid names its columns by the market they price
# instead of by their selections, and only a named result market is read.
# Format: Dict of lowercase market name to market and its selections.
RESULT_MARKETS_BY_NAME = {
    "money line": (MARKET_MONEYLINE, SELECTIONS_2WAY),
    "1x2": (MARKET_1X2, SELECTIONS_1X2),
}

# What: Words a column title must contain to name each result market.
# Business rule: Bwin titles a derived market such as a set winner like the
# full-match one, so a titled column is trusted only when its title names the
# result market.
# Format: Dict of market identifier to tuple of lowercase accent-free words.
RESULT_TITLE_MARKERS = {
    MARKET_1X2: ("1x2", "resultado"),
    MARKET_MONEYLINE: ("2 way", "money line"),
}

# What: Words that mark a column title as a partial-result market.
# Business rule: A set, half, period, map, or single-game column is not the match
# result, and neither is a handicap or draw-no-bet one, so its title disqualifies
# the column whatever its labels say. A bare "tiempo" is not listed because the
# regular-time result is titled with it.
# Format: Tuple of lowercase accent-free words.
DERIVED_TITLE_MARKERS = (
    "set",
    "parte",
    "periodo",
    "descanso",
    "1t",
    "2t",
    "jugador",
    "juego",
    "mitad",
    "cuarto",
    "tercio",
    "1er tiempo",
    "1o tiempo",
    "2o tiempo",
    "primer tiempo",
    "segundo tiempo",
    "mapa",
    "entrada",
    "inning",
    "asalto",
    "handicap",
    "sin empate",
    "empate no",
)

# What: Sports whose untitled two-way column is never read as a moneyline.
# Business rule: A football result always has a draw, so a column labelled only
# "1" and "2" is a draw-no-bet or qualification price unless its title says
# otherwise.
# Format: Frozenset of normalized sport identifiers.
DRAW_SPORTS = frozenset({"football", "futsal"})


class GroupContext(NamedTuple):
    """
    Everything about one captured group that its events share.

    Parameters
    ----------
    sport : str
        Normalized sport identifier.
    competition : str
        Competition name from the group header or the capture.
    source_url : str
        URL the group was captured from.
    columns : tuple[tuple[str, ...], ...]
        Market column labels, one tuple per rendered column.
    titles : tuple[str, ...]
        Market names the grid header gave its columns, empty when unrecorded.
    captured_at : datetime
        UTC capture timestamp.
    raw_file : str
        Source capture path.

    Note
    ----
    Keeping the group fields here stops each event helper from threading seven
    parameters of its own.
    """

    sport: str
    competition: str
    source_url: str
    columns: tuple[tuple[str, ...], ...]
    titles: tuple[str, ...]
    captured_at: datetime
    raw_file: str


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
        Provider kickoff label, such as ``Hoy``.
    event_time : str or None
        Provider local kickoff time, such as ``13:30``, empty for a countdown.
    source_url : str
        URL the event was captured from.
    captured_at : datetime
        UTC capture timestamp.
    raw_file : str
        Source capture path.
    """

    sport: str
    competition: str
    event_name: str
    home_team: str
    away_team: str
    date_label: str
    event_time: str | None
    source_url: str
    captured_at: datetime
    raw_file: str


def sport_route_name(route: str) -> str:
    """
    Read the sport name of a Bwin sport route.

    Parameters
    ----------
    route : str
        Route segment such as ``fútbol-4``, or a bare sport name.

    Returns
    -------
    str
        Lowercase accent-free route name without its numeric suffix.
    """
    return SPORT_ROUTE_SUFFIX_PATTERN.sub("", _normalized(unquote(route)))


def resolve_sport(route: str) -> str:
    """
    Map a Bwin sport route to a stable sport identifier.

    Parameters
    ----------
    route : str
        Route segment such as ``fútbol-4``, or a bare sport name.

    Returns
    -------
    str
        Stable sport identifier, or a slug derived from the input.

    Note
    ----
    An unknown route becomes a slug rather than a bare ``unknown``, so a new
    sport stays distinguishable instead of hiding among the rest. The slug joins
    its words with underscores, as every normalized sport identifier does.
    """
    name = sport_route_name(route)
    if not name:
        return "unknown"
    if name in SPORT_BY_ROUTE:
        return SPORT_BY_ROUTE[name]
    return "_".join(re.split(r"[\s/-]+", name)).strip("_") or "unknown"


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


def _strip_accents(value: str) -> str:
    """
    Remove the accents a provider label may carry.

    Parameters
    ----------
    value : str
        Text to fold.

    Returns
    -------
    str
        Text with combining marks removed.
    """
    decomposed = unicodedata.normalize("NFKD", value)
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def _normalized(value: str) -> str:
    """
    Fold provider text into the form provider labels are compared in.

    Parameters
    ----------
    value : str
        Text to fold.

    Returns
    -------
    str
        Trimmed, accent-free, lowercase text.
    """
    return _strip_accents(_clean_text(value)).casefold()


def _group_columns(wrapper: Tag) -> tuple[tuple[str, ...], ...]:
    """
    Read the market column labels a captured group renders.

    Parameters
    ----------
    wrapper : bs4.element.Tag
        Captured group wrapper.

    Returns
    -------
    tuple[tuple[str, ...], ...]
        One tuple of selection labels per rendered market column.
    """
    return tuple(
        tuple(_clean_text(label.get_text()) for label in header.select(MARKET_LABEL_SELECTOR))
        for header in wrapper.select(MARKET_COLUMN_SELECTOR)
    )


def _group_titles(wrapper: Tag) -> tuple[str, ...]:
    """
    Read the market titles the capture recorded for a group's columns.

    Parameters
    ----------
    wrapper : bs4.element.Tag
        Captured group wrapper.

    Returns
    -------
    tuple[str, ...]
        One market name per recorded column, empty when the capture recorded
        none.
    """
    raw = _clean_text(wrapper.get(MARKETS_ATTRIBUTE))
    return tuple(part.strip() for part in raw.split(MARKET_TITLE_SEPARATOR) if part.strip())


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
    A widget grid renders no competition header, so the name the capture
    recorded is used whenever the header does not name one.
    """
    header = wrapper.select_one(COMPETITION_SELECTOR)
    if header is not None:
        name = _clean_text(header.get_text())
        if name:
            return name
    return _clean_text(wrapper.get(COMPETITION_ATTRIBUTE))


def _aligned_titles(titles: tuple[str, ...], count: int) -> tuple[str, ...]:
    """
    Return recorded column titles only when they describe every column.

    Parameters
    ----------
    titles : tuple[str, ...]
        Market titles the capture recorded for the group.
    count : int
        Number of market columns the group rendered.

    Returns
    -------
    tuple[str, ...]
        Recorded titles, or one empty title per column when they do not align.

    Note
    ----
    A header that recorded a different number of titles than the group rendered
    is not a reliable guide, so the columns are then treated as untitled.
    """
    if len(titles) != count:
        return ("",) * count
    return titles


def _is_derived_title(title: str) -> bool:
    """
    Tell whether a column title names a partial-result or derived market.

    Parameters
    ----------
    title : str
        Market name the grid header rendered for the column.

    Returns
    -------
    bool
        True when the title carries a derived-market word.
    """
    normalized = _normalized(title)
    return any(marker in normalized for marker in DERIVED_TITLE_MARKERS)


def _names_result(title: str, market: str) -> bool:
    """
    Tell whether a column title names the full-match result market.

    Parameters
    ----------
    title : str
        Market name the grid header rendered for the column.
    market : str
        Normalized market identifier the column labels suggest.

    Returns
    -------
    bool
        True when the title names that market and no partial-result market.
    """
    if _is_derived_title(title):
        return False
    normalized = _normalized(title)
    return any(marker in normalized for marker in RESULT_TITLE_MARKERS.get(market, ()))


def _column_market(
    labels: tuple[str, ...], title: str
) -> tuple[str, tuple[tuple[str, str], ...]] | None:
    """
    Classify one market column of a captured group.

    Parameters
    ----------
    labels : tuple[str, ...]
        Selection labels the column header renders.
    title : str
        Market name the grid header gave the column, empty when unrecorded.

    Returns
    -------
    tuple[str, tuple[tuple[str, str], ...]] or None
        Market identifier and selection mapping, or None when the column does
        not price a result market.

    Note
    ----
    A titled column must also be named by its title, because Bwin renders a set
    winner and a match winner with the same selection labels.
    """
    market = RESULT_MARKETS_BY_LABELS.get(tuple(_normalized(label) for label in labels))
    if market is None:
        return None
    if title and not _names_result(title, market[0]):
        return None
    return market


def _is_ambiguous_untitled(
    index: int, market: str, context: GroupContext
) -> bool:
    """
    Tell whether an untitled result column may price something else.

    Parameters
    ----------
    index : int
        Position of the column in the group.
    market : str
        Normalized market identifier the column labels suggest.
    context : GroupContext
        Shared group fields holding the column labels and titles.

    Returns
    -------
    bool
        True when the column cannot be trusted as the full-match result.

    Note
    ----
    Without a title of its own, a column is told from a set winner or a
    draw-no-bet price only by what surrounds it. It is refused when the group
    recorded a derived title it could belong to, when another column carries the
    same labels, or when the sport cannot have a two-way result.
    """
    if any(_is_derived_title(title) for title in context.titles):
        return True
    if market == MARKET_MONEYLINE and context.sport in DRAW_SPORTS:
        return True
    labels = [tuple(_normalized(label) for label in column) for column in context.columns]
    return labels.count(labels[index]) > 1


def _market_by_name(label: str) -> tuple[str, tuple[tuple[str, str], ...]] | None:
    """
    Classify a six-pack column that is labelled with its market name.

    Parameters
    ----------
    label : str
        Column label the six-pack grid renders.

    Returns
    -------
    tuple[str, tuple[tuple[str, str], ...]] or None
        Market identifier and selection mapping, or None when the label does not
        name a result market.
    """
    return RESULT_MARKETS_BY_NAME.get(_normalized(label))


def _grid_pairs(
    groups: list[Tag], context: GroupContext
) -> list[tuple[Tag, tuple[str, tuple[tuple[str, str], ...]]]]:
    """
    Pair each labelled market column with the option group that prices it.

    Parameters
    ----------
    groups : list[bs4.element.Tag]
        Option groups of one event row, in column order.
    context : GroupContext
        Shared group fields holding the column labels and titles.

    Returns
    -------
    list[tuple[bs4.element.Tag, tuple[str, tuple[tuple[str, str], ...]]]]
        Option group and market of every column that prices a result.
    """
    titles = _aligned_titles(context.titles, len(groups))
    pairs: list[tuple[Tag, tuple[str, tuple[tuple[str, str], ...]]]] = []
    for index, group in enumerate(groups):
        market = _column_market(context.columns[index], titles[index])
        if market is None:
            continue
        if not titles[index] and _is_ambiguous_untitled(index, market[0], context):
            continue
        pairs.append((group, market))
    return pairs


def _six_pack_pairs(
    groups: list[Tag], context: GroupContext
) -> list[tuple[Tag, tuple[str, tuple[tuple[str, str], ...]]]]:
    """
    Pair each market-named six-pack column with the option group that prices it.

    Parameters
    ----------
    groups : list[bs4.element.Tag]
        Option groups of one event row, in column order.
    context : GroupContext
        Shared group fields holding the column labels.

    Returns
    -------
    list[tuple[bs4.element.Tag, tuple[str, tuple[tuple[str, str], ...]]]]
        Option group and market of every column that prices a result.
    """
    labels = tuple(label for column in context.columns for label in column)
    if len(labels) != len(groups):
        return []
    pairs: list[tuple[Tag, tuple[str, tuple[tuple[str, str], ...]]]] = []
    for index, group in enumerate(groups):
        market = _market_by_name(labels[index])
        if market is not None:
            pairs.append((group, market))
    return pairs


def _market_pairs(
    event: Tag, context: GroupContext
) -> list[tuple[Tag, tuple[str, tuple[tuple[str, str], ...]]]]:
    """
    Pair the market columns of an event row with their option groups.

    Parameters
    ----------
    event : bs4.element.Tag
        Event row to inspect.
    context : GroupContext
        Shared group fields holding the column labels and titles.

    Returns
    -------
    list[tuple[bs4.element.Tag, tuple[str, tuple[tuple[str, str], ...]]]]
        Option group and market of every column that prices a result.

    Note
    ----
    A standard grid renders one option group per market column while a six-pack
    renders one per column label, so the pairing is chosen by which count
    matches. A row that matches neither is skipped, because guessing would
    misalign a price with the selection it is quoted for.
    """
    groups = event.select(OPTION_GROUP_SELECTOR)
    if len(groups) == len(context.columns):
        return _grid_pairs(groups, context)
    return _six_pack_pairs(groups, context)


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
    the caller, which knows how many selections it expects. Bwin prints a dot as
    the decimal separator, and the Spanish comma form is accepted as well.
    """
    if not raw or UNAVAILABLE_PRICE_PATTERN.match(raw):
        return None
    try:
        odds = Decimal(raw.replace(",", "."))
    except InvalidOperation:
        return None
    if not odds.is_finite() or odds <= 1:
        return None
    return odds


def _selection_prices(group: Tag) -> list[Decimal]:
    """
    Read the usable prices from one market column.

    Parameters
    ----------
    group : bs4.element.Tag
        Option group of one market column.

    Returns
    -------
    list[Decimal]
        Decimal odds in selection order, skipping selections with no price.

    Note
    ----
    A selection the provider is not offering renders no price element, and an
    out-of-range price means the markup moved under us; both are dropped so the
    caller can compare the remaining count with the market shape.
    """
    prices: list[Decimal] = []
    for selection in group.select(OPTION_SELECTOR):
        node = selection.select_one(PRICE_SELECTOR)
        price = _parse_price(_clean_text(node.get_text()) if node is not None else "")
        if price is not None:
            prices.append(price)
    return prices


def _unlined_prices(
    group: Tag, selections: tuple[tuple[str, str], ...]
) -> list[Decimal] | None:
    """
    Read the price of every selection of a market column.

    Parameters
    ----------
    group : bs4.element.Tag
        Option group of one market column.
    selections : tuple[tuple[str, str], ...]
        Selections the market is expected to price, in order.

    Returns
    -------
    list[Decimal] or None
        Decimal odds in selection order, or None when the column carries a line
        value or is not fully priced.

    Note
    ----
    A lined column quotes a handicap or a total the quote schema does not model,
    so it is refused rather than stored with the wrong meaning.
    """
    if group.select_one(LINE_ATTRIBUTE_SELECTOR) is not None:
        return None
    prices = _selection_prices(group)
    if len(prices) != len(selections):
        return None
    return prices


def _result_markets(
    event: Tag, context: GroupContext
) -> list[tuple[str, tuple[tuple[str, str], ...], list[Decimal]]]:
    """
    Read every priced result market of one event row.

    Parameters
    ----------
    event : bs4.element.Tag
        Event row to read.
    context : GroupContext
        Shared group fields holding the column labels and titles.

    Returns
    -------
    list[tuple[str, tuple[tuple[str, str], ...], list[Decimal]]]
        Market identifier, its selections, and one price per selection.
    """
    markets: list[tuple[str, tuple[tuple[str, str], ...], list[Decimal]]] = []
    for group, (market, selections) in _market_pairs(event, context):
        prices = _unlined_prices(group, selections)
        if prices is not None:
            markets.append((market, selections, prices))
    return markets


def _prematch_label(event: Tag) -> tuple[str, str | None] | None:
    """
    Read the kickoff label of an event that has not started.

    Parameters
    ----------
    event : bs4.element.Tag
        Event row to inspect.

    Returns
    -------
    tuple[str, str or None] or None
        Provider kickoff label and local time, or None when the event is in
        play.

    Note
    ----
    Bwin prints either a dated label such as ``Hoy / 19:00`` or a countdown such
    as ``Comienza en 58 min``; a countdown keeps its own text as the label and
    reports no clock time instead of inventing one.
    """
    timer = event.select_one(PREMATCH_TIMER_SELECTOR)
    if timer is None:
        return None
    text = _clean_text(timer.get_text())
    if not text:
        return None
    match = KICKOFF_LABEL_PATTERN.match(text)
    if match is None:
        return text, None
    return match.group("label"), match.group("time")


def _event_context(event: Tag, context: GroupContext) -> EventContext | None:
    """
    Read the fields every market of an event row shares.

    Parameters
    ----------
    event : bs4.element.Tag
        Event row to read.
    context : GroupContext
        Shared group fields holding the capture metadata.

    Returns
    -------
    EventContext or None
        Shared event fields, or None when the event is already in play.

    Raises
    ------
    BwinParseError
        If the row does not name exactly two participants.
    """
    label = _prematch_label(event)
    if label is None:
        return None
    date_label, event_time = label
    participants = [_clean_text(node.get_text()) for node in event.select(PARTICIPANT_SELECTOR)]
    if len(participants) != 2:
        raise BwinParseError(f"Expected two participants; got {len(participants)}")
    home, away = participants
    if not home or not away:
        raise BwinParseError("An event contains an empty participant name")
    return EventContext(
        sport=context.sport,
        competition=context.competition,
        event_name=f"{home} v {away}",
        home_team=home,
        away_team=away,
        date_label=date_label,
        event_time=event_time,
        source_url=context.source_url,
        captured_at=context.captured_at,
        raw_file=context.raw_file,
    )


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
        )
        for (selection, label), odds in zip(selections, prices, strict=True)
    ]


def _event_quotes(event: Tag, context: GroupContext) -> list[Quote]:
    """
    Extract the result-market quotes of one event row.

    Parameters
    ----------
    event : bs4.element.Tag
        Event row to parse.
    context : GroupContext
        Shared group fields holding the capture metadata.

    Returns
    -------
    list[Quote]
        Quotes for the row's result markets, empty when it has none.

    Raises
    ------
    BwinParseError
        If the row does not name exactly two participants.

    Note
    ----
    A column without a fully priced option group contributes nothing, so an
    event whose result market is not offered is skipped instead of failing the
    capture.
    """
    event_context = _event_context(event, context)
    if event_context is None:
        return []
    quotes: list[Quote] = []
    for market, selections, prices in _result_markets(event, context):
        quotes.extend(_build_quotes(event_context, market, selections, prices))
    return quotes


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
    BwinParseError
        If an event row does not name exactly two participants.
    """
    sport = resolve_sport(_clean_text(wrapper.get(SPORT_ATTRIBUTE)))
    if not is_sport_of_interest(sport):
        return []
    context = GroupContext(
        sport=sport,
        competition=_group_competition(wrapper),
        source_url=_clean_text(wrapper.get(SOURCE_ATTRIBUTE)) or default_source,
        columns=_group_columns(wrapper),
        titles=_group_titles(wrapper),
        captured_at=captured_at,
        raw_file=raw_file,
    )
    quotes: list[Quote] = []
    for event in wrapper.select(EVENT_SELECTOR):
        quotes.extend(_event_quotes(event, context))
    return quotes


def parse_captured_events(
    html: str,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str = "",
) -> list[Quote]:
    """
    Extract result markets from a captured Bwin page.

    Parameters
    ----------
    html : str
        Rendered Bwin HTML produced by a capture.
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
    BwinParseError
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
        raise BwinParseError(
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
    BwinError
        If the parser rejects the page.
    """
    try:
        quotes = parser(
            html,
            source_url=source_url,
            captured_at=captured_at,
            raw_file=raw_file,
        )
    except BwinParseError as exc:
        suffix = f" {error_hint}" if error_hint else ""
        raise BwinError(f"{exc}{suffix}") from exc
    quotes_path = append_quotes(data_dir, quotes, captured_at, output_format)
    return quotes, quotes_path

