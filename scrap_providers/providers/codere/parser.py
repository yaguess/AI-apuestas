"""Parse Codere event cards into normalized result-market quotes.

Codere renders its public sportsbook as an Ionic/Angular single-page app, so a
capture holds the DOM the coupon produced rather than a server-rendered page.
Every pre-match event is one ``sp-game-item`` card, and its result market is the
first button group whose labels name a result:

=====================  ==============  ========
Button labels          Market          Prices
=====================  ==============  ========
``1``/``X``/``2``      ``1X2``         3
``1``/``2``            ``moneyline``   2
=====================  ==============  ========

Cards whose exposed market is a total, a both-teams-to-score, or a single
outcome are skipped: their labels name something other than a result, and a
market the coupon only partly prices would misalign a price with a selection.
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, NamedTuple

from bs4 import BeautifulSoup, Tag

from ...common_functions.constants import (
    MARKET_1X2,
    MARKET_MONEYLINE,
    SELECTIONS_1X2,
    SELECTIONS_2WAY,
)
from ...common_functions.models import Quote
from ...common_functions.sports import is_sport_of_interest
from .errors import CodereError, CodereParseError
from .storage import PROVIDER, append_quotes

# What: Attribute marking one captured Codere event group.
# Business rule: The parser only reads groups a capture produced, so unrelated
# markup in a saved page cannot invent quotes.
# Format: Bare HTML attribute name.
GROUP_ATTRIBUTE = "data-codere-group"

# What: Attribute naming the sport a captured group belongs to.
# Business rule: A card that does not name its own sport inherits the sport the
# capture opened the page for.
# Format: Bare HTML attribute name.
SPORT_ATTRIBUTE = "data-codere-sport"

# What: Attribute naming the page a captured group came from.
# Business rule: Quotes must record where they were observed, which can differ
# from the URL passed to the parser.
# Format: Bare HTML attribute name.
SOURCE_ATTRIBUTE = "data-codere-source"

# What: Attribute carrying the competition the capture already resolved.
# Business rule: A card does not always render its competition, so the capture
# supplies the page's competition as a fallback.
# Format: Bare HTML attribute name.
COMPETITION_ATTRIBUTE = "data-codere-competition"

# What: CSS selector for a captured event group wrapper.
# Business rule: Only wrapper groups are parsed.
# Format: CSS attribute selector.
GROUP_SELECTOR = f"[{GROUP_ATTRIBUTE}]"

# What: CSS selector for one event row.
# Business rule: A row is the one event unit every coupon page renders the same
# way: a home card puts a single row inside its game element, while a competition
# page puts the whole event list inside one such element, so keying on the row
# keeps both pages parseable with one selector.
# Format: CSS element-and-class selector.
EVENT_SELECTOR = ".game-row"

# What: CSS selector for the competition label a card renders.
# Business rule: The named league is the card's own competition source, and it
# is the only element that also carries the sport icon.
# Format: CSS element-and-class selector.
COMPETITION_SELECTOR = "p.most-wanted-league"

# What: CSS selector for the sport icon beside the competition label.
# Business rule: The icon file names the sport, which is how a coupon page that
# mixes sports keeps every quote attributed correctly.
# Format: CSS element-and-class selector.
SPORT_ICON_SELECTOR = "img.most-wanted-league__icon"

# What: Pattern of a sport icon URL.
# Business rule: The file name embeds the provider sport handle, which is the
# most specific sport signal a card carries. A handle may be hyphenated, such as
# ``table-tennis``; missing it would file the card under the page's sport.
# Format: Regular expression with the named group handle.
SPORT_ICON_PATTERN = re.compile(r"icon-(?P<handle>[a-z0-9_-]+)-color\.svg")

# What: CSS selector for the participant names of a card.
# Business rule: A result market needs exactly two named participants, and the
# scores the coupon also renders live outside this container.
# Format: CSS element-and-class selector.
PARTICIPANT_SELECTOR = ".participants p"

# What: CSS selectors for participants in cards that use set-score components.
# Business rule: Tennis cards may render names in set-score rows instead of
# the standard participants container, but both layouts represent the same
# two result-market participants.
# Format: CSS selector list.
# What: CSS selector for a left participant in set-score cards.
# Business rule: Set-score tennis layouts repeat the participant in each set,
# so the first matching left name identifies the home participant.
# Format: CSS descendant selector.
SET_LEFT_PARTICIPANT_SELECTOR = "sp-game-score-sets p.sp-text-title.sp-text-left"

# What: CSS selector for a right participant in set-score cards.
# Business rule: Set-score tennis layouts repeat the participant in each set,
# and score nodes are excluded so the first matching name is the away participant.
# Format: CSS descendant selector.
SET_RIGHT_PARTICIPANT_SELECTOR = (
    "sp-game-score-sets p.sp-text-title.sp-text-right:not(.sp-text-color-score)"
)

# What: CSS selector for one result button group of a card.
# Business rule: A card exposes one button group per market, so the group is the
# unit a market is recognised in.
# Format: CSS element-and-class selector.
MARKET_GROUP_SELECTOR = ".game-buttons"

# What: CSS selector for one clickable result button.
# Business rule: A market's shape is the number of result buttons it renders.
# Format: CSS element-and-class selector.
SELECTION_SELECTOR = ".result-button"

# What: CSS selector for the label inside a result button.
# Business rule: The label decides whether a button group is a result market.
# Format: CSS element-and-class selector.
SELECTION_LABEL_SELECTOR = ".sp-button-text-name"

# What: CSS selector for the price inside a result button.
# Business rule: Decimal odds are read from this element rather than from the
# button label, which also carries totals and handicap text.
# Format: CSS element-and-class selector.
PRICE_SELECTOR = ".current-odd"

# What: CSS selector for the kickoff label of a pre-match card.
# Business rule: Pre-match cards render a day and time, and the competition
# label shares the date-time styling, so it is excluded here.
# Format: CSS element-and-class selector with a negation.
KICKOFF_SELECTOR = "p.sp-text-color-date-time:not(.most-wanted-league)"

# What: CSS selector for the period label of an in-play card.
# Business rule: The coupon mixes live events into its coupon, and a live event
# is out of scope for a pre-match capture.
# Format: CSS element-and-class selector.
IN_PLAY_SELECTOR = "p.sp-text-color-date-time-live"

# What: Pattern of a pre-match kickoff label.
# Business rule: Codere prints a leading day and a trailing time, such as
# ``Hoy 19:00`` or ``26 Dic 16:00``.
# Format: Regular expression with named groups label and time.
KICKOFF_TEXT_PATTERN = re.compile(r"^(?P<label>.+?)\s+(?P<time>\d{1,2}:\d{2})$")

# What: Pattern of a provider value that cannot be used as a price.
# Business rule: A selection the coupon is not offering must not become a quote.
# Format: Regular expression matched against the trimmed price text.
UNAVAILABLE_PRICE_PATTERN = re.compile(r"^[-\u2013\u2014]+$")

# What: Character Codere uses between the integer and fraction of an odd.
# Business rule: Spanish locale odds are printed as ``1,75`` and must be read as
# decimals rather than as text.
# Format: Single character.
PRICE_DECIMAL_SEPARATOR = ","

# What: Character decimal odds are expressed with internally.
# Business rule: The provider separator is normalized to this before parsing.
# Format: Single character.
PRICE_DECIMAL_POINT = "."

# What: Result markets keyed by the selection labels a button group renders.
# Business rule: Only a group whose labels spell a complete result becomes a
# quote, so a total, a both-teams-to-score, or a single outcome is left alone.
# Format: Dict of label tuple to market identifier with its selection mapping.
MARKET_BY_LABELS = {
    tuple(label for _, label in SELECTIONS_1X2): (MARKET_1X2, SELECTIONS_1X2),
    tuple(label for _, label in SELECTIONS_2WAY): (MARKET_MONEYLINE, SELECTIONS_2WAY),
}

# What: Codere sport handle to normalized sport identifier.
# Business rule: The handle is the provider's own stable sport key, so mapping it
# keeps a Codere quote attributable the same way another provider's is.
# Format: Dict of lowercase provider handle to lowercase sport identifier.
SPORT_BY_HANDLE = {
    "soccer": "football",
    "futsal": "futsal",
    "basketball": "basketball",
    "ebasket": "ebasket",
    "tennis": "tennis",
    "tenis": "tennis",
    "table-tennis": "table_tennis",
    "table_tennis": "table_tennis",
    "handball": "handball",
    "volleyball": "volleyball",
    "american-football": "american_football",
    "american_football": "american_football",
    "efootball": "efootball",
    "eamerican": "eamerican",
    "baseball": "baseball",
    "ice-hockey": "ice_hockey",
    "ice_hockey": "ice_hockey",
    "darts": "darts",
    "snooker": "snooker",
    "boxeo": "boxing",
    "artes-marciales": "mma",
    "artes_marciales": "mma",
    "cycling": "cycling",
    "golf": "golf",
    "motorsport": "motorsport",
    "pelota": "pelota",
    "padel": "padel",
    "rugby": "rugby_union",
    "horse-racing": "horse_racing",
    "horse_racing": "horse_racing",
    "greyhound-racing": "greyhound_racing",
    "greyhound_racing": "greyhound_racing",
    "cine": "cine",
    "musica": "musica",
    "politica": "politica",
}


class EventContext(NamedTuple):
    """
    Everything about one event that its markets share.

    Parameters
    ----------
    sport : str
        Normalized sport identifier.
    competition : str
        Competition name from the card or the capture.
    event_name : str
        Display name of the event.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.
    date_label : str
        Provider date label, such as ``26 Dic``.
    event_time : str
        Provider local kickoff time, such as ``19:00``.
    source_url : str
        URL the event was captured from.
    captured_at : datetime
        UTC capture timestamp.
    raw_file : str
        Source capture path.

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


def resolve_sport(handle: str) -> str:
    """
    Map a Codere sport handle to a stable sport identifier.

    Parameters
    ----------
    handle : str
        Provider sport handle, such as ``table_tennis``.

    Returns
    -------
    str
        Stable sport identifier, or a slug derived from the input.

    Note
    ----
    Unknown handles become a slug rather than a bare ``unknown``, so a new sport
    stays distinguishable instead of hiding among the rest. The slug uses
    underscores, as every normalized sport identifier does, so a handle such as
    ``rugby-league`` matches the sport the other providers report.
    """
    name = _clean_text(handle).lower()
    if not name:
        return "unknown"
    if name in SPORT_BY_HANDLE:
        return SPORT_BY_HANDLE[name]
    return "_".join(re.split(r"[\s/_-]+", name)).strip("_") or "unknown"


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


def _icon_handle(src: str | None) -> str:
    """
    Read the sport handle a card's icon file name carries.

    Parameters
    ----------
    src : str or None
        Icon URL rendered by the card.

    Returns
    -------
    str
        Provider sport handle, or an empty string when the icon names none.
    """
    match = SPORT_ICON_PATTERN.search(_clean_text(src))
    return match.group("handle") if match else ""


def _card_sport(card: Tag, fallback: str) -> str:
    """
    Resolve the sport one card belongs to.

    Parameters
    ----------
    card : bs4.element.Tag
        Event card to read.
    fallback : str
        Normalized sport the capture recorded for the page.

    Returns
    -------
    str
        Normalized sport identifier.

    Note
    ----
    A coupon page mixes a highlighted sport with the site-wide most-wanted
    events, so the card's own icon outranks the page the capture came from.
    """
    icon = card.select_one(SPORT_ICON_SELECTOR)
    handle = _icon_handle(icon.get("src")) if icon is not None else ""
    return resolve_sport(handle) if handle else fallback


def _find_kickoff(card: Tag) -> tuple[str, str] | None:
    """
    Read the kickoff label from a pre-match card.

    Parameters
    ----------
    card : bs4.element.Tag
        Event card to inspect.

    Returns
    -------
    tuple[str, str] or None
        Date label and local time, or None when the card is not pre-match.
    """
    if card.select_one(IN_PLAY_SELECTOR) is not None:
        return None
    node = card.select_one(KICKOFF_SELECTOR)
    if node is None:
        return None
    match = KICKOFF_TEXT_PATTERN.match(_clean_text(node.get_text()))
    if match is None:
        return None
    return match.group("label"), match.group("time")


def _group_labels(group: Tag) -> list[str]:
    """
    Read the selection labels a button group renders.

    Parameters
    ----------
    group : bs4.element.Tag
        Result button group to read.

    Returns
    -------
    list[str]
        Trimmed label per button, in render order.
    """
    labels: list[str] = []
    for button in group.select(SELECTION_SELECTOR):
        node = button.select_one(SELECTION_LABEL_SELECTOR)
        labels.append(_clean_text(node.get_text()) if node is not None else "")
    return labels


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
        odds = Decimal(raw.replace(PRICE_DECIMAL_SEPARATOR, PRICE_DECIMAL_POINT))
    except InvalidOperation:
        return None
    if not odds.is_finite() or odds <= 1:
        return None
    return odds


def _selection_prices(group: Tag) -> list[Decimal]:
    """
    Read the usable prices from one button group.

    Parameters
    ----------
    group : bs4.element.Tag
        Result button group to read.

    Returns
    -------
    list[Decimal]
        Decimal odds in render order, skipping buttons with no usable price.

    Note
    ----
    An out-of-range or missing price means the coupon is not offering that
    selection, so it is dropped and the caller compares the remaining count with
    the market shape.
    """
    prices: list[Decimal] = []
    for button in group.select(SELECTION_SELECTOR):
        node = button.select_one(PRICE_SELECTOR)
        if node is None:
            continue
        price = _parse_price(_clean_text(node.get_text()))
        if price is not None:
            prices.append(price)
    return prices


def _result_selections(card: Tag) -> tuple[str, tuple[tuple[str, str], ...], list[Decimal]] | None:
    """
    Read the priced result market of an event card.

    Parameters
    ----------
    card : bs4.element.Tag
        Event card to read.

    Returns
    -------
    tuple[str, tuple[tuple[str, str], ...], list[Decimal]] or None
        Market identifier, its selections, and one price per selection, or None
        when the card exposes no complete result market.

    Note
    ----
    The first group that names a result decides the card. A group that names one
    but leaves a selection unpriced ends the search instead of silently falling
    through, because a card holding two result markets has no defined primary.
    """
    for group in card.select(MARKET_GROUP_SELECTOR):
        shape = MARKET_BY_LABELS.get(tuple(_group_labels(group)))
        if shape is None:
            continue
        market_name, selections = shape
        prices = _selection_prices(group)
        if len(prices) != len(selections):
            return None
        return market_name, selections, prices
    return None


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
    card: Tag,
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
    card : bs4.element.Tag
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
    CodereParseError
        If the card does not name exactly two participants.
    """
    kickoff = _find_kickoff(card)
    if kickoff is None:
        return None
    date_label, event_time = kickoff
    participants = [_clean_text(node.get_text()) for node in card.select(PARTICIPANT_SELECTOR)]
    if not participants:
        left = card.select(SET_LEFT_PARTICIPANT_SELECTOR)
        right = card.select(SET_RIGHT_PARTICIPANT_SELECTOR)
        left_names = [_clean_text(node.get_text()) for node in left]
        right_names = [_clean_text(node.get_text()) for node in right]
        unique_left_names = list(dict.fromkeys(name for name in left_names if name))
        if len(unique_left_names) >= 2:
            participants = unique_left_names[:2]
        elif any(right_names):
            participants = [
                next(name for name in left_names if name),
                next(name for name in right_names if name),
            ]
        else:
            participants = []
    if len(participants) != 2:
        raise CodereParseError(f"Expected two participants; got {len(participants)}")
    home, away = participants
    if not home or not away:
        raise CodereParseError("An event contains an empty participant name")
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
        )
        for (selection, label), odds in zip(selections, prices, strict=True)
    ]


def _event_quotes(
    card: Tag,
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
    card : bs4.element.Tag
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
        Quotes for the card's result market, empty when it has none.

    Raises
    ------
    CodereParseError
        If the card does not name exactly two participants.
    """
    context = _event_context(
        card,
        sport=sport,
        competition=competition,
        source_url=source_url,
        captured_at=captured_at,
        raw_file=raw_file,
    )
    if context is None:
        return []
    priced = _result_selections(card)
    if priced is None:
        return []
    market_name, selections, prices = priced
    return _build_quotes(context, market_name, selections, prices)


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
        Competition from the card's own label, else from the capture, else empty.
    """
    label = wrapper.select_one(COMPETITION_SELECTOR)
    if label is not None:
        name = _clean_text(label.get_text())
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
        Quotes for every pre-match event in the group whose sport is in scope.

    Raises
    ------
    CodereParseError
        If a card does not name exactly two participants.

    Note
    ----
    A card of a sport the project does not follow is skipped before it is read,
    so a race or an awards card cannot fail the capture over its participants.
    """
    fallback_sport = resolve_sport(_clean_text(wrapper.get(SPORT_ATTRIBUTE)))
    competition = _group_competition(wrapper)
    source_url = _clean_text(wrapper.get(SOURCE_ATTRIBUTE)) or default_source
    quotes: list[Quote] = []
    for card in wrapper.select(EVENT_SELECTOR):
        sport = _card_sport(card, fallback_sport)
        if not is_sport_of_interest(sport):
            continue
        quotes.extend(
            _event_quotes(
                card,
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
    Extract result markets from a captured Codere page.

    Parameters
    ----------
    html : str
        Rendered Codere HTML produced by a capture.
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
    CodereParseError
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
        raise CodereParseError(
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
    CodereError
        If the parser rejects the page.
    """
    try:
        quotes = parser(
            html,
            source_url=source_url,
            captured_at=captured_at,
            raw_file=raw_file,
        )
    except CodereParseError as exc:
        suffix = f" {error_hint}" if error_hint else ""
        raise CodereError(f"{exc}{suffix}") from exc
    quotes_path = append_quotes(data_dir, quotes, captured_at, output_format)
    return quotes, quotes_path
