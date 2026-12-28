"""Parse Winamax event cards into normalized result-market quotes.

Winamax renders its coupon with a client-side widget, so a capture holds the DOM
the widget produced rather than a server-rendered page. Every pre-match event
shares one card shape, and the market it shows is classified by the labels of
its outcomes:

===============================  ==============  ========
Outcome labels                   Market          Prices
===============================  ==============  ========
participant, ``Empate``, rival   ``1X2``         3
participant, rival               ``moneyline``   2
===============================  ==============  ========

The widget names most of its classes after the component that rendered them, so
only the site's own semantic hooks are used: the ``match-card`` test id, the
``bet-group`` and ``odd-button`` class names, and the hooks that carry the
participant, competition, outcome label, and live-indicator markup. Total,
handicap, and double-chance cards are skipped, because their labels carry a line
value the schema does not model or are not a match result. Two outcomes are the
match winner only when each label reads as the participant on its side.
"""

from __future__ import annotations

import re
import unicodedata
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
from .errors import WinamaxError, WinamaxParseError
from .storage import PROVIDER, append_quotes

# What: Attribute marking one captured winamax event card group.
# Business rule: The parser only reads groups a capture produced, so unrelated
# markup in a saved page cannot invent quotes.
# Format: Bare HTML attribute name.
GROUP_ATTRIBUTE = "data-winamax-group"

# What: Attribute naming the sport a captured group belongs to.
# Business rule: Winamax identifies a sport by a numeric route id, which the
# capture records so the parser can normalize it without re-deriving the URL.
# Format: Bare HTML attribute name.
SPORT_ATTRIBUTE = "data-winamax-sport"

# What: Attribute naming the page a captured group came from.
# Business rule: Quotes must record where they were observed, which can differ
# from the URL passed to the parser.
# Format: Bare HTML attribute name.
SOURCE_ATTRIBUTE = "data-winamax-source"

# What: CSS selector for a captured event card group wrapper.
# Business rule: Only wrapper groups are parsed.
# Format: CSS attribute selector.
GROUP_SELECTOR = f"[{GROUP_ATTRIBUTE}]"

# What: CSS selector for one event card.
# Business rule: Winamax tags every coupon card with this test-id prefix, which
# is what separates a match card from the promotional cards beside it.
# Format: CSS attribute-prefix selector.
CARD_SELECTOR = '[data-testid^="match-card-"]'

# What: CSS selector for the market group of a card.
# Business rule: A card renders each pre-match market in one of these groups;
# other groups in a card belong to widgets this parser does not model.
# Format: CSS class selector.
MARKET_GROUP_SELECTOR = ".bet-group-template"

# What: CSS selector for one priced outcome of a market group.
# Business rule: A market's shape is the number of outcomes it renders.
# Format: CSS class selector.
OUTCOME_SELECTOR = ".bet-group-outcome-odd"

# What: CSS selector for the decimal price inside one outcome.
# Business rule: The price is read from this node rather than from the outcome
# text, which also carries percentages and outcome labels.
# Format: CSS class selector.
PRICE_SELECTOR = ".odd-button-value"

# What: CSS selector for the badge that marks an event as in play.
# Business rule: In-play events are out of scope, and their cards also show live
# clocks and live-only markets.
# Format: CSS attribute selector.
IN_PLAY_SELECTOR = '[data-testid="live-indicator"]'

# What: Label the provider prints for the draw outcome.
# Business rule: A three-outcome market is a match result only when its middle
# outcome is the draw, which is how a double-chance card is told apart.
# Format: Lowercase Spanish outcome label.
DRAW_LABEL = "empate"

# What: Pattern of an outcome label that describes a line instead of an outcome.
# Business rule: Total and handicap outcomes name a line ("más de 16,5",
# "Panionios -24.5"), and a market built from them is not a result market.
# Format: Regular expression matched anywhere in a trimmed label.
LINE_LABEL_PATTERN = re.compile(
    r"^(más de|menos de|over|under)\b|\d+[,.]\d+|[+-]\s?\d+(?:[,.]\d+)?$", re.IGNORECASE
)

# What: Outcome labels that answer a question instead of naming a participant.
# Business rule: They are short enough to pass for an abbreviated name ("No" for
# "Novak"), so they are ruled out before labels are compared with names.
# Format: Frozenset of lowercase unaccented labels.
ANSWER_LABELS = frozenset({"si", "no", "par", "impar"})

# What: Pattern of one word of a participant name or outcome label.
# Business rule: Labels and names are compared word by word, without punctuation.
# Format: Regular expression matching a run of letters and digits.
WORD_PATTERN = re.compile(r"[^\W_]+")

# What: Sports whose two-way market is never the plain match result.
# Business rule: A football match can end level, so two outcomes there are a
# draw-no-bet or a qualification market even when they name both teams.
# Format: Frozenset of normalized sport identifiers.
THREE_WAY_ONLY_SPORTS = frozenset({"football"})

# What: Pattern of a pre-match kickoff label.
# Business rule: A pre-match card starts with its time, optionally preceded by a
# day label; in-play and interrupted cards show a period or a status instead.
# Format: Regular expression with named groups label and time.
TIME_LABEL_PATTERN = re.compile(r"^(?:(?P<label>[^,]+),\s*)?(?P<time>\d{1,2}:\d{2})$")

# What: Pattern of a provider value that cannot be used as a price.
# Business rule: Winamax prints a dash for an outcome it is not offering, and
# that outcome must not become a quote.
# Format: Regular expression matched against the trimmed price text.
UNAVAILABLE_PRICE_PATTERN = re.compile(r"^[-\u2013\u2014]+$")

# What: Separator the provider prints between the decimals of an odd.
# Business rule: Spanish prices use a decimal comma, which ``Decimal`` would read
# as a thousands separator, so it is normalized before parsing.
# Format: Single-character decimal separator.
DECIMAL_SEPARATOR = ","

# What: Normalized decimal separator written into the parsed price.
# Business rule: Every quote stores odds in the dot-decimal form the rest of the
# pipeline reads.
# Format: Single-character decimal separator.
DECIMAL_POINT = "."

# What: Winamax route sport id to normalized sport identifier.
# Business rule: Route ids are stable, provider-independent sources of the sport,
# so every winamax quote is attributed the way another provider would attribute
# it. Ids of promotional hubs such as ``Supercuotas`` are deliberately absent.
# Format: Dict of route id string to lowercase sport identifier.
SPORT_BY_ID = {
    "1": "football",
    "2": "basketball",
    "3": "baseball",
    "4": "ice_hockey",
    "5": "tennis",
    "6": "handball",
    "7": "floorball",
    "9": "golf",
    "10": "boxing",
    "11": "motorsport",
    "12": "rugby_union",
    "13": "australian_football",
    "15": "bandy",
    "16": "american_football",
    "17": "cycling",
    "19": "snooker",
    "20": "table_tennis",
    "21": "cricket",
    "22": "darts",
    "23": "volleyball",
    "26": "water_polo",
    "33": "chess",
    "40": "formula_1",
    "43": "alpine_skiing",
    "44": "biathlon",
    "46": "cross_country_skiing",
    "48": "ski_jumping",
    "117": "mma",
    "9992": "rugby_league",
    "9994": "esports",
}

# What: Spanish sport name to normalized sport identifier.
# Business rule: The navigation and page titles name sports in Spanish, so a
# capture may stamp a name instead of a route id.
# Format: Dict of lowercase unaccented sport name to lowercase sport identifier.
SPORT_BY_NAME = {
    "futbol": "football",
    "baloncesto": "basketball",
    "beisbol": "baseball",
    "hockey hielo": "ice_hockey",
    "tenis": "tennis",
    "tenis de mesa": "table_tennis",
    "balonmano": "handball",
    "golf": "golf",
    "boxeo": "boxing",
    "automovilismo": "motorsport",
    "formula 1": "formula_1",
    "rugby union": "rugby_union",
    "rugby league": "rugby_league",
    "futbol australiano": "australian_football",
    "futbol americano": "american_football",
    "ciclismo": "cycling",
    "snooker": "snooker",
    "cricket": "cricket",
    "dardos": "darts",
    "voleibol": "volleyball",
    "waterpolo": "water_polo",
    "ajedrez": "chess",
    "mma": "mma",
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
        Competition name from the card header.
    event_name : str
        Display name of the event.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.
    date_label : str or None
        Provider day label, or None when the card names only a time.
    event_time : str
        Provider local kickoff time, such as ``17:00``.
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
    date_label: str | None
    event_time: str
    source_url: str
    captured_at: datetime
    raw_file: str


def resolve_sport(identifier: str) -> str:
    """
    Map a Winamax route id or sport name to a stable sport identifier.

    Parameters
    ----------
    identifier : str
        Route sport id, such as ``1``, or a Spanish sport name.

    Returns
    -------
    str
        Stable sport identifier, or a slug derived from the input.

    Note
    ----
    Unknown identifiers become a slug rather than a bare ``unknown``, so a new
    sport stays distinguishable instead of hiding among the rest.
    """
    key = _sport_key(identifier)
    if not key:
        return "unknown"
    if key in SPORT_BY_ID:
        return SPORT_BY_ID[key]
    if key in SPORT_BY_NAME:
        return SPORT_BY_NAME[key]
    return "-".join(key.replace("/", " ").split())


def _sport_key(identifier: str) -> str:
    """
    Reduce a provider sport identifier to its lookup form.

    Parameters
    ----------
    identifier : str
        Route sport id or sport name.

    Returns
    -------
    str
        Trimmed, lowercase, unaccented identifier.
    """
    decomposed = unicodedata.normalize("NFKD", _clean_text(identifier).lower())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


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


def _text_leaves(card: Tag) -> list[Tag]:
    """
    List the innermost elements of a card that print text.

    Parameters
    ----------
    card : bs4.element.Tag
        Event card to inspect.

    Returns
    -------
    list[bs4.element.Tag]
        Elements without child elements whose text is not empty, in page order.

    Note
    ----
    Winamax generates its class names anew on every site update, so a card is
    read by where its texts stand instead of by those names.
    """
    return [
        node
        for node in card.find_all(True)
        if not node.find(True) and _clean_text(node.get_text())
    ]


def _sibling_text(node: Tag, *, before: bool) -> str:
    """
    Read the text of the nearest sibling that prints any.

    Parameters
    ----------
    node : bs4.element.Tag
        Element whose siblings are inspected.
    before : bool
        Whether to look before the element instead of after it.

    Returns
    -------
    str
        Sibling text, or an empty string when no sibling prints any.
    """
    siblings = node.find_previous_siblings(True) if before else node.find_next_siblings(True)
    texts = (_clean_text(sibling.get_text()) for sibling in siblings)
    return next((text for text in texts if text), "")


def _kickoff_node(card: Tag) -> Tag | None:
    """
    Find the element printing the kickoff time of a pre-match event card.

    Parameters
    ----------
    card : bs4.element.Tag
        Event card to inspect.

    Returns
    -------
    bs4.element.Tag or None
        Element carrying the time, or None when the card is not pre-match.
    """
    for node in _text_leaves(card):
        if TIME_LABEL_PATTERN.match(_clean_text(node.get_text())):
            return node
    return None


def _kickoff_label(node: Tag) -> tuple[str | None, str]:
    """
    Read the day and time of a kickoff element.

    Parameters
    ----------
    node : bs4.element.Tag
        Element carrying the kickoff time.

    Returns
    -------
    tuple[str or None, str]
        Day label, or None when the card names none, and local time.

    Note
    ----
    The day is printed either in front of the time or in an element of its own
    right before it. A participant name never stands there, because the names
    surround the block that holds both.
    """
    day, _, time = _clean_text(node.get_text()).rpartition(",")
    if not day and not _sibling_text(node, before=False):
        day = _sibling_text(node, before=True)
    return day or None, time.strip()


def _competition(card: Tag) -> str:
    """
    Read the competition name of an event card.

    Parameters
    ----------
    card : bs4.element.Tag
        Event card to inspect.

    Returns
    -------
    str
        First text of the card, which its header opens with, or an empty string.
    """
    leaves = _text_leaves(card)
    return _clean_text(leaves[0].get_text()) if leaves else ""


def _participants(kickoff: Tag, card: Tag) -> tuple[str, str]:
    """
    Read the two participant names of an event card.

    Parameters
    ----------
    kickoff : bs4.element.Tag
        Element carrying the kickoff time.
    card : bs4.element.Tag
        Event card holding that element.

    Returns
    -------
    tuple[str, str]
        Home and away participant names.

    Raises
    ------
    WinamaxParseError
        If the kickoff does not stand between two names.

    Note
    ----
    The card prints the home name, the kickoff, and the away name side by side,
    so the innermost block with a text on both sides is the kickoff's own.
    """
    node = kickoff
    while node is not card and node is not None:
        home, away = _sibling_text(node, before=True), _sibling_text(node, before=False)
        if home and away:
            return home, away
        node = node.parent
    raise WinamaxParseError("The kickoff does not stand between two participants")


def _outcome_pairs(market: Tag) -> list[tuple[str | None, Decimal | None]]:
    """
    Read one label and one price per outcome of a market group.

    Parameters
    ----------
    market : bs4.element.Tag
        Market group to read.

    Returns
    -------
    list[tuple[str or None, Decimal or None]]
        Label and decimal odds of every outcome, in render order.

    Note
    ----
    The label is printed right before the block holding the price. A missing
    label or price is kept as None so the caller can compare the outcome count
    with the market shape it expects.
    """
    pairs: list[tuple[str | None, Decimal | None]] = []
    for outcome in market.select(OUTCOME_SELECTOR):
        price = outcome.select_one(PRICE_SELECTOR)
        label = _sibling_text(price.parent, before=True) if price is not None else ""
        pairs.append((label or None, _parse_price(_price_text(price))))
    return pairs


def _price_text(node: Tag | None) -> str:
    """
    Read the trimmed price text of an outcome.

    Parameters
    ----------
    node : bs4.element.Tag or None
        Element carrying the price text.

    Returns
    -------
    str
        Trimmed price text, or an empty string when the outcome has none.
    """
    return _clean_text(node.get_text()) if node is not None else ""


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
    the caller, which knows how many outcomes it expects.
    """
    if not raw or UNAVAILABLE_PRICE_PATTERN.match(raw):
        return None
    try:
        odds = Decimal(raw.replace(DECIMAL_SEPARATOR, DECIMAL_POINT))
    except InvalidOperation:
        return None
    if not odds.is_finite() or odds <= 1:
        return None
    return odds


def _is_draw(label: str | None) -> bool:
    """
    Tell whether an outcome label names the draw.

    Parameters
    ----------
    label : str or None
        Outcome label to inspect.

    Returns
    -------
    bool
        True when the label is the provider's draw label.
    """
    return bool(label) and label.strip().lower() == DRAW_LABEL


def _are_result_labels(labels: list[str | None]) -> bool:
    """
    Tell whether every outcome label names an outcome instead of a line.

    Parameters
    ----------
    labels : list[str or None]
        Outcome labels to inspect.

    Returns
    -------
    bool
        True when no label is missing or describes a line.
    """
    return all(bool(label) and not LINE_LABEL_PATTERN.search(label) for label in labels)


def _words(text: str) -> list[str]:
    """
    Split a name or label into comparable words.

    Parameters
    ----------
    text : str
        Participant name or outcome label.

    Returns
    -------
    list[str]
        Lowercase unaccented words without punctuation.
    """
    return WORD_PATTERN.findall(_sport_key(text))


def _shortens_word(short: str, word: str) -> bool:
    """
    Tell whether a label word is one name word, whole or shortened.

    Parameters
    ----------
    short : str
        Label word.
    word : str
        Participant name word.

    Returns
    -------
    bool
        True when both start alike and the name word holds every letter of the
        label word in order, as in ``utd`` for ``united``.
    """
    letters = iter(word)
    return short[0] == word[0] and all(letter in letters for letter in short)


def _joins_beginnings(short: str, words: list[str]) -> bool:
    """
    Tell whether a label word is built from the beginnings of name words.

    Parameters
    ----------
    short : str
        Label word, or what is left of it.
    words : list[str]
        Participant name words still available, in order.

    Returns
    -------
    bool
        True for initials and similar forms, such as ``psg`` or ``lafc``.
    """
    if not short:
        return True
    return any(
        short.startswith(word[:size]) and _joins_beginnings(short[size:], words[index + 1 :])
        for index, word in enumerate(words)
        for size in range(1, len(word) + 1)
    )


def _names_participant(label: str, participant: str) -> bool:
    """
    Tell whether an outcome label names a participant.

    Parameters
    ----------
    label : str
        Outcome label to inspect.
    participant : str
        Participant name printed by the card.

    Returns
    -------
    bool
        True when every word of the label is a full or shortened part of the name.

    Note
    ----
    Outcome labels may abbreviate the name ("M. Halvorsen", "Man Utd", "PSG"). A
    word the name does not explain ("Hull o Empate") means another market.
    """
    words = _words(label)
    names = _words(participant)
    if not words or " ".join(words) in ANSWER_LABELS:
        return False
    return all(
        any(_shortens_word(word, name) for name in names) or _joins_beginnings(word, names)
        for word in words
    )


def _market_shape(
    labels: list[str | None], participants: tuple[str, str] | None = None
) -> tuple[str, tuple[tuple[str, str], ...]] | None:
    """
    Classify a market group by the outcomes it renders.

    Parameters
    ----------
    labels : list[str or None]
        Outcome labels of the market group, in render order.
    participants : tuple[str, str] or None
        Home and away names, without which no two-way market is recognized.

    Returns
    -------
    tuple[str, tuple[tuple[str, str], ...]] or None
        Market identifier and selection mapping, or None for other shapes.

    Note
    ----
    Three outcomes are a match result only when the middle one is the draw, and
    two are a result only when they name the home and the away participant.
    """
    if not _are_result_labels(labels):
        return None
    if len(labels) == len(SELECTIONS_1X2) and _is_draw(labels[1]):
        return MARKET_1X2, SELECTIONS_1X2
    if participants is None or len(labels) != len(SELECTIONS_2WAY):
        return None
    if all(map(_names_participant, labels, participants)):
        return MARKET_MONEYLINE, SELECTIONS_2WAY
    return None


def _result_selections(
    market: Tag, participants: tuple[str, str] | None = None
) -> tuple[str, tuple[tuple[str, str], ...], list[Decimal]] | None:
    """
    Read one market group as a priced result market.

    Parameters
    ----------
    market : bs4.element.Tag
        Market group to read.
    participants : tuple[str, str] or None
        Home and away names, without which no two-way market is recognized.

    Returns
    -------
    tuple[str, tuple[tuple[str, str], ...], list[Decimal]] or None
        Market identifier, its selections, and one price per outcome, or None
        when the group is not a complete result market.

    Note
    ----
    A market is complete when every outcome carries a usable price; anything
    else would misalign a price with the outcome it belongs to.
    """
    pairs = _outcome_pairs(market)
    if any(price is None for _label, price in pairs):
        return None
    shape = _market_shape([label for label, _price in pairs], participants)
    if shape is None:
        return None
    market_name, selections = shape
    return market_name, selections, [price for _label, price in pairs]


def _result_markets(
    card: Tag, context: EventContext
) -> list[tuple[str, tuple[tuple[str, str], ...], list[Decimal]]]:
    """
    Read every priced result market of an event card.

    Parameters
    ----------
    card : bs4.element.Tag
        Event card to read.
    context : EventContext
        Shared event fields holding the sport and participant names.

    Returns
    -------
    list[tuple[str, tuple[tuple[str, str], ...], list[Decimal]]]
        Market identifier, selections, and prices, at most one entry for the
        three-way result and one for the two-way result.

    Note
    ----
    When several groups have the same outcomes, the first one the card shows wins.
    """
    participants = (context.home_team, context.away_team)
    by_market: dict[str, tuple[str, tuple[tuple[str, str], ...], list[Decimal]]] = {}
    for group in card.select(MARKET_GROUP_SELECTOR):
        priced = _result_selections(group, participants)
        if priced is None:
            continue
        if priced[0] == MARKET_MONEYLINE and context.sport in THREE_WAY_ONLY_SPORTS:
            continue
        by_market.setdefault(priced[0], priced)
    return list(by_market.values())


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
    WinamaxParseError
        If the card does not name two participants.
    """
    if card.select_one(IN_PLAY_SELECTOR) is not None:
        return None
    kickoff = _kickoff_node(card)
    if kickoff is None:
        return None
    date_label, event_time = _kickoff_label(kickoff)
    home, away = _participants(kickoff, card)
    return EventContext(
        sport=sport,
        competition=_competition(card),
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
    WinamaxParseError
        If the card does not name exactly two participants.
    """
    context = _event_context(
        card,
        sport=sport,
        source_url=source_url,
        captured_at=captured_at,
        raw_file=raw_file,
    )
    if context is None:
        return []
    return [
        quote
        for market_name, selections, prices in _result_markets(card, context)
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
        Captured event group wrapper.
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
    WinamaxParseError
        If a card does not name exactly two participants.
    """
    sport = resolve_sport(_clean_text(wrapper.get(SPORT_ATTRIBUTE)))
    if not is_sport_of_interest(sport):
        return []
    source_url = _clean_text(wrapper.get(SOURCE_ATTRIBUTE)) or default_source
    quotes: list[Quote] = []
    for card in wrapper.select(CARD_SELECTOR):
        quotes.extend(
            _event_quotes(
                card,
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
    Extract result markets from a captured Winamax page.

    Parameters
    ----------
    html : str
        Rendered Winamax HTML produced by a capture.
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
    WinamaxParseError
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
        raise WinamaxParseError(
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
    WinamaxError
        If the parser rejects the page.
    """
    try:
        quotes = parser(
            html,
            source_url=source_url,
            captured_at=captured_at,
            raw_file=raw_file,
        )
    except WinamaxParseError as exc:
        suffix = f" {error_hint}" if error_hint else ""
        raise WinamaxError(f"{exc}{suffix}") from exc
    quotes_path = append_quotes(data_dir, quotes, captured_at, output_format)
    return quotes, quotes_path
