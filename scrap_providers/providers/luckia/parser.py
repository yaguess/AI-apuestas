"""Parse Luckia pre-match coupon captures into normalized result-market quotes.

Luckia publishes its sportsbook through SBTech's client-side HTML5 app, which
the operator embeds in its Spanish site as the ``sbtechBC`` frame of every sport
page. The app renders the coupon into the DOM, so a capture holds the markup the
app produced rather than a JSON payload, and prices are read back from the
marked event rows the capture wrote.

Every priced market of an event is one ``lp-event__picks-group`` carrying the
provider's own bet-type identifier in ``data-bettypeid``, and every runner
declares its role in ``data-pick``. A market is read only when the label the
provider gives that identifier and the declared runners both spell a full-match
result:

================================================  =====================  =============
Provider market label                             Declared pick roles    Market
================================================  =====================  =============
``1X2``                                           ``1`` / ``X`` / ``2``  ``1X2``
``Ganador``                                       ``1`` / ``2``          ``moneyline``
``Ganador del partido (incl. prórroga)``          ``1`` / ``2``          ``moneyline``
``Ganador (incl. prórroga y penaltis)``           ``1`` / ``2``          ``moneyline``
================================================  =====================  =============

The label comes from the coupon's own market selector, and it is what makes a
market's identity unambiguous: the operator reuses one bet-type identifier under
different labels, and it publishes markets whose runners look exactly like a
result while paying differently. ``1X2 - 2UP (Pago anticipado)``,
``1X2 - 1UP (Pago anticipado)``, ``1X2 - Hándicap``, ``1X2 de los primeros 10
minutos del partido``, ``Doble oportunidad``, and ``Ganador sin empate`` all
render participant/draw/participant or participant/participant runners, so each
of them is rejected here by its own label instead of by its shape.

A sport can declare more than one whole-match result, because a period-limited
result and a result extended into extra time are both published for it; one
``1X2`` and one ``moneyline`` are then read, and a row with a declared result
that is not fully priced is skipped rather than served from another market.
"""

from __future__ import annotations

import json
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
from ...common_functions.sports import SPORTS_OF_INTEREST, is_sport_of_interest
from .errors import LuckiaError, LuckiaParseError
from .storage import PROVIDER, append_quotes

# What: Attribute marking one captured Luckia event row.
# Business rule: The parser only reads rows a capture produced, so unrelated
# markup in a saved page cannot invent quotes.
# Format: Bare HTML attribute name.
GROUP_ATTRIBUTE = "data-luckia-group"

# What: Attribute naming the sport a captured row belongs to.
# Business rule: The sportsbook mixes sports on one page, and the page the
# capture opened is the only statement of which sport a row was priced under.
# Format: Bare HTML attribute name.
SPORT_ATTRIBUTE = "data-luckia-sport"

# What: Attribute naming the page a captured row came from.
# Business rule: Quotes must record where they were observed, which can differ
# from the URL passed to the parser.
# Format: Bare HTML attribute name.
SOURCE_ATTRIBUTE = "data-luckia-source"

# What: Attribute carrying the competition the capture resolved.
# Business rule: A row does not render its own competition, so the capture
# supplies the heading of the family the row was listed under.
# Format: Bare HTML attribute name.
COMPETITION_ATTRIBUTE = "data-luckia-competition"

# What: Attribute holding the coupon's own market catalogue.
# Business rule: The provider's label per bet-type identifier is what
# identifies a market, so the capture carries the catalogue verbatim.
# Format: Bare HTML attribute name on the element holding the JSON payload.
CATALOGUE_ATTRIBUTE = "data-luckia-markets"

# What: CSS selector for the coupon's market catalogue.
# Business rule: The catalogue is a JSON payload rather than rendered markup,
# so it is addressed by the attribute that carries it.
# Format: CSS attribute selector.
CATALOGUE_SELECTOR = f"script[{CATALOGUE_ATTRIBUTE}]"

# What: CSS selector for one captured event row.
# Business rule: Only rows a capture marked are parsed.
# Format: CSS attribute selector.
EVENT_SELECTOR = f"[{GROUP_ATTRIBUTE}]"

# What: CSS selector for the participant names of a row.
# Business rule: A result market needs exactly two named participants.
# Format: CSS element-and-class selector.
PARTICIPANT_SELECTOR = ".lp-event__team-name-text"

# What: CSS selector for the kickoff label of a pre-match row.
# Business rule: The label is the local day and, once the provider knows it,
# the local kickoff time of the event.
# Format: CSS element-and-class selector.
KICKOFF_SELECTOR = ".lp-event__extra-date"

# What: CSS selector for one priced market of a row.
# Business rule: A row renders one group per market, so the group is the unit a
# market is recognised in.
# Format: CSS element-and-class selector.
MARKET_GROUP_SELECTOR = ".lp-event__picks-group"

# What: Attribute carrying the provider bet-type identifier of a market group.
# Business rule: The identifier is the key into the provider's own market
# catalogue, which is where a market's label is declared.
# Format: Bare HTML attribute name.
BET_TYPE_ATTRIBUTE = "data-bettypeid"

# What: CSS selector for one priced runner of a market group.
# Business rule: A market's shape is the runner roles it declares.
# Format: CSS element-and-class selector.
SELECTION_SELECTOR = ".lp-event__pick"

# What: Attribute declaring the role one runner plays in its market.
# Business rule: The provider states whether a runner is the home side, the
# draw, or the away side, which is what aligns prices with selections.
# Format: Bare HTML attribute name.
PICK_ATTRIBUTE = "data-pick"

# What: CSS selector for the price inside a runner.
# Business rule: Iterating prices and roles together needs one price element
# per runner, addressed independently of the runner's label.
# Format: CSS element-and-class selector.
PRICE_SELECTOR = ".lp-event__pick-content"

# What: Provider market label to normalized market with its selections.
# Business rule: Only a label the provider itself uses for a whole-match result
# becomes a quote, so a promo variant, a period market, a handicap, or a
# draw-no-bet that renders the same runners stays out.
# Format: Dict of case-folded Spanish label to market identifier with selections.
RESULT_MARKETS = {
    "1x2": (MARKET_1X2, SELECTIONS_1X2),
    "ganador": (MARKET_MONEYLINE, SELECTIONS_2WAY),
    "ganador del partido (incl. prórroga)": (MARKET_MONEYLINE, SELECTIONS_2WAY),
    "ganador (incl. prórroga y penaltis)": (MARKET_MONEYLINE, SELECTIONS_2WAY),
}

# What: Pattern of a pre-match kickoff label.
# Business rule: The provider prints a day label and, once the kickoff hour is
# known, a trailing local time, such as ``02 ene`` or ``24 dic 12:00``.
# Format: Regular expression with named groups label and time.
KICKOFF_TEXT_PATTERN = re.compile(
    r"^(?P<label>.+?)(?:[ ,]+(?P<time>\d{1,2}:\d{2}))?$"
)

# What: Pattern of a provider value that cannot be used as a price.
# Business rule: A runner the coupon is not offering must not become a quote.
# Format: Regular expression matched against the trimmed price text.
UNAVAILABLE_PRICE_PATTERN = re.compile(r"^[-\u2013\u2014]+$")

# What: Character the provider uses between the integer and fraction of an odd.
# Business rule: Spanish locale odds are printed as ``1,75`` and must be read as
# decimals rather than as text.
# Format: Single character.
PRICE_DECIMAL_SEPARATOR = ","

# What: Character decimal odds are expressed with internally.
# Business rule: The provider separator is normalized to this before parsing.
# Format: Single character.
PRICE_DECIMAL_POINT = "."

# What: Luckia sport slug to normalized sport identifier.
# Business rule: The provider names its sports in the site's own routes, so
# mapping those slugs keeps a Luckia quote attributable the same way another
# provider's is. The sportsbook spells two sports differently from the marketing
# site, so both spellings are mapped.
# Format: Dict of lowercase provider slug to lowercase sport identifier.
SPORT_BY_SLUG = {
    "futbol": "football",
    "futbol-sala": "futsal",
    "baloncesto": "basketball",
    "tenis": "tennis",
    "tenis-mesa": "table_tennis",
    "tenis-de-mesa": "table_tennis",
    "balonmano": "handball",
    "voleibol": "volleyball",
    "beisbol": "baseball",
    "hockey-hielo": "ice_hockey",
    "futbol-americano": "american_football",
    "futbol-australiano": "australian_football",
    "boxeo": "boxing",
    "mma": "mma",
    "mixed-martial-arts-mma": "mma",
    "dardos": "darts",
    "rugby": "rugby_union",
    "ciclismo": "cycling",
    "formula-1": "motorsport",
    "moto-gp": "motorsport",
    "golf": "golf",
    "snooker-billar": "snooker",
    "e-sports-counter-strike": "esports",
    "e-sports-league-of-legends": "esports",
}

Market = tuple[str, tuple[tuple[str, str], ...]]

Parser = Callable[..., list[Quote]]


class EventContext(NamedTuple):
    """
    Metadata shared by every quote of one event.

    Parameters
    ----------
    sport : str
        Stable sport identifier.
    competition : str
        Competition the event belongs to.
    event_name : str
        Display name of the event.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.
    date_label : str
        Provider day label, such as ``24 dic``.
    event_time : str or None
        Provider local kickoff time, absent while the hour is unpublished.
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
    event_time: str | None
    source_url: str
    captured_at: datetime
    raw_file: str


def resolve_sport(slug: str) -> str:
    """
    Map a Luckia sport page slug to a stable sport identifier.

    Parameters
    ----------
    slug : str
        Provider sport slug, such as ``tenis-mesa``.

    Returns
    -------
    str
        Stable sport identifier, or a slug derived from the input.

    Note
    ----
    Unknown slugs become a slug rather than a bare ``unknown``, so a sport the
    provider adds stays distinguishable instead of hiding among the rest. A slug
    that spells a sport in scope with hyphens takes that sport's identifier.
    """
    name = _clean_text(slug).lower()
    if not name:
        return "unknown"
    if name in SPORT_BY_SLUG:
        return SPORT_BY_SLUG[name]
    derived = "-".join(part for part in name.replace("/", " ").split() if part) or "unknown"
    identifier = derived.replace("-", "_")
    return identifier if identifier in SPORTS_OF_INTEREST else derived


def parse_captured_events(
    html: str,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str = "",
) -> list[Quote]:
    """
    Extract result markets from a captured Luckia page.

    Parameters
    ----------
    html : str
        Rendered Luckia HTML produced by a capture.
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
    LuckiaParseError
        If no trustworthy quotes can be extracted, or a row that declares a
        result market does not name exactly two participants.

    Note
    ----
    Only rows and catalogues written by a capture are read, so extra markup in a
    saved page cannot invent quotes.
    """
    soup = BeautifulSoup(html, "html.parser")
    catalogue = _market_catalogue(soup)
    quotes: list[Quote] = []
    for row in soup.select(EVENT_SELECTOR):
        quotes.extend(
            _event_quotes(
                row,
                catalogue=catalogue,
                source_url=source_url,
                captured_at=captured_at,
                raw_file=raw_file,
            )
        )
    if not quotes:
        raise LuckiaParseError(
            "No result-market quotes found. The capture may be empty, may hold "
            "only markets this parser does not model, or may have been taken "
            "from a coupon that publishes none of its own."
        )
    return _deduplicate(quotes)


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
    LuckiaError
        If the parser rejects the page.
    """
    try:
        quotes = parser(
            html,
            source_url=source_url,
            captured_at=captured_at,
            raw_file=raw_file,
        )
    except LuckiaParseError as exc:
        suffix = f" {error_hint}" if error_hint else ""
        raise LuckiaError(f"{exc}{suffix}") from exc
    quotes_path = append_quotes(data_dir, quotes, captured_at, output_format)
    return quotes, quotes_path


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


def _market_catalogue(soup: BeautifulSoup) -> dict[str, str]:
    """
    Read the provider's own label for each bet-type identifier.

    Parameters
    ----------
    soup : bs4.BeautifulSoup
        Parsed capture document.

    Returns
    -------
    dict[str, str]
        Market label per bet-type identifier, empty when the capture carries no
        readable catalogue.
    """
    node = soup.select_one(CATALOGUE_SELECTOR)
    if node is None:
        return {}
    try:
        payload = json.loads(node.get_text() or "{}")
    except json.JSONDecodeError:
        return {}
    if not isinstance(payload, dict):
        return {}
    return {
        str(key): _clean_text(value)
        for key, value in payload.items()
        if isinstance(value, str)
    }


def _declared_shape(group: Tag, catalogue: dict[str, str]) -> Market | None:
    """
    Read the market a group's bet-type identifier is declared to be.

    Parameters
    ----------
    group : bs4.element.Tag
        Market group to inspect.
    catalogue : dict[str, str]
        Market label per bet-type identifier.

    Returns
    -------
    Market or None
        Normalized market with its selections, or None when the group declares
        an identifier the catalogue names no result for.

    Note
    ----
    An identifier the catalogue does not name is left alone, because a market
    the coupon does not label cannot be told apart from a promo variant that
    renders the same runners.
    """
    bet_type = _clean_text(group.get(BET_TYPE_ATTRIBUTE))
    if not bet_type:
        return None
    return RESULT_MARKETS.get(_clean_text(catalogue.get(bet_type, "")).casefold())


def _result_markets(
    row: Tag,
    catalogue: dict[str, str],
) -> list[tuple[str, tuple[tuple[str, str], ...], list[Decimal]]]:
    """
    Read the priced three-way and two-way results of one event row.

    Parameters
    ----------
    row : bs4.element.Tag
        Captured event row to read.
    catalogue : dict[str, str]
        Market label per bet-type identifier.

    Returns
    -------
    list[tuple[str, tuple[tuple[str, str], ...], list[Decimal]]]
        Market identifier, its selections, and one price per selection, at most
        once per market and empty when the row declares no result market.
    """
    results: dict[str, tuple[str, tuple[tuple[str, str], ...], list[Decimal]]] = {}
    for result in _priced_results(row, catalogue) or []:
        results.setdefault(result[0], result)
    return list(results.values())


def _priced_results(
    row: Tag,
    catalogue: dict[str, str],
) -> list[tuple[str, tuple[tuple[str, str], ...], list[Decimal]]] | None:
    """
    Collect every priced whole-match result one event row declares.

    Parameters
    ----------
    row : bs4.element.Tag
        Captured event row to read.
    catalogue : dict[str, str]
        Market label per bet-type identifier.

    Returns
    -------
    list[tuple[str, tuple[tuple[str, str], ...], list[Decimal]]] or None
        Market, selections, and prices per declared result, or None when a
        declared result does not match its own declaration.

    Note
    ----
    A declared result whose runners or prices do not match it ends the row, so a
    coupon caught mid-update is skipped instead of being served from another
    market that renders the same runners.
    """
    candidates: list[tuple[str, tuple[tuple[str, str], ...], list[Decimal]]] = []
    for group in row.select(MARKET_GROUP_SELECTOR):
        shape = _declared_shape(group, catalogue)
        if shape is None:
            continue
        market_name, selections = shape
        prices = _complete_prices(group, selections)
        if prices is None:
            return None
        candidates.append((market_name, selections, prices))
    return candidates


def _complete_prices(group: Tag, selections: tuple[tuple[str, str], ...]) -> list[Decimal] | None:
    """
    Read a market group's prices when its runners match its own declaration.

    Parameters
    ----------
    group : bs4.element.Tag
        Market group to read.
    selections : tuple[tuple[str, str], ...]
        Selection identifiers with the runner role the provider declares.

    Returns
    -------
    list[Decimal] or None
        One price per declared selection, or None when the group's runners are
        not exactly the declared ones in the declared order, or when one of them
        is not priced.
    """
    if tuple(_pick_roles(group)) != tuple(label for _, label in selections):
        return None
    prices = _selection_prices(group)
    return prices if len(prices) == len(selections) else None


def _pick_roles(group: Tag) -> list[str]:
    """
    Read the runner roles one market group declares.

    Parameters
    ----------
    group : bs4.element.Tag
        Market group to read.

    Returns
    -------
    list[str]
        Declared role per runner, in render order.
    """
    return [_clean_text(node.get(PICK_ATTRIBUTE)) for node in group.select(SELECTION_SELECTOR)]


def _selection_prices(group: Tag) -> list[Decimal]:
    """
    Read the usable prices from one market group.

    Parameters
    ----------
    group : bs4.element.Tag
        Market group to read.

    Returns
    -------
    list[Decimal]
        Decimal odds in render order.

    Note
    ----
    A runner without an element, or with a price the coupon is not offering,
    contributes nothing, so the caller compares the returned length with the
    market's declared shape.
    """
    prices: list[Decimal] = []
    for node in group.select(SELECTION_SELECTOR):
        price_node = node.select_one(PRICE_SELECTOR)
        raw = _clean_text(price_node.get_text()) if price_node is not None else ""
        price = _parse_price(raw)
        if price is None:
            continue
        prices.append(price)
    return prices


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


def _find_kickoff(row: Tag) -> tuple[str, str | None] | None:
    """
    Read the kickoff label from one pre-match row.

    Parameters
    ----------
    row : bs4.element.Tag
        Event row to inspect.

    Returns
    -------
    tuple[str, str or None] or None
        Day label and local time, or None when the row renders no day label.

    Note
    ----
    The provider prints a day label for every pre-match event but the local
    time only once it is published, so an absent time is normal rather than a
    sign the event is not pre-match. The label is already expressed in the
    provider's Spanish market timezone.
    """
    node = row.select_one(KICKOFF_SELECTOR)
    if node is None:
        return None
    match = KICKOFF_TEXT_PATTERN.match(_clean_text(node.get_text()))
    if match is None:
        return None
    return match.group("label"), match.group("time")


def _event_context(row: Tag, *, source_url: str, captured_at: datetime, raw_file: str) -> EventContext | None:
    """
    Read the fields every market of an event shares.

    Parameters
    ----------
    row : bs4.element.Tag
        Captured event row to read.
    source_url : str
        URL the row was captured from.
    captured_at : datetime
        UTC capture timestamp.
    raw_file : str
        Source capture path.

    Returns
    -------
    EventContext or None
        Shared event fields, or None when the row renders no kickoff label.

    Raises
    ------
    LuckiaParseError
        If the row does not name exactly two participants, or names one of them
        with an empty text.
    """
    kickoff = _find_kickoff(row)
    if kickoff is None:
        return None
    date_label, event_time = kickoff
    participants = [_clean_text(node.get_text()) for node in row.select(PARTICIPANT_SELECTOR)]
    if len(participants) != 2:
        raise LuckiaParseError(f"Expected two participants; got {len(participants)}")
    home, away = participants
    if not home or not away:
        raise LuckiaParseError("An event contains an empty participant name")
    return EventContext(
        sport=resolve_sport(_clean_text(row.get(SPORT_ATTRIBUTE))),
        competition=_clean_text(row.get(COMPETITION_ATTRIBUTE)),
        event_name=f"{home} v {away}",
        home_team=home,
        away_team=away,
        date_label=date_label,
        event_time=event_time,
        source_url=_clean_text(row.get(SOURCE_ATTRIBUTE)) or source_url,
        captured_at=captured_at,
        raw_file=raw_file,
    )


def _event_quotes(
    row: Tag,
    *,
    catalogue: dict[str, str],
    source_url: str,
    captured_at: datetime,
    raw_file: str,
) -> list[Quote]:
    """
    Extract the quotes of every result market of one captured event row.

    Parameters
    ----------
    row : bs4.element.Tag
        Captured event row to parse.
    catalogue : dict[str, str]
        Market label per bet-type identifier.
    source_url : str
        URL associated with the capture.
    captured_at : datetime
        UTC capture timestamp.
    raw_file : str
        Source capture path.

    Returns
    -------
    list[Quote]
        Quotes for the row's result markets, empty when it declares none or
        when its sport is out of scope.

    Raises
    ------
    LuckiaParseError
        If a row declaring a result market does not name two participants.
    """
    if not is_sport_of_interest(resolve_sport(_clean_text(row.get(SPORT_ATTRIBUTE)))):
        return []
    results = _result_markets(row, catalogue)
    if not results:
        return []
    context = _event_context(
        row,
        source_url=source_url,
        captured_at=captured_at,
        raw_file=raw_file,
    )
    if context is None:
        return []
    return [quote for result in results for quote in _build_quotes(context, *result)]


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


def _deduplicate(quotes: list[Quote]) -> list[Quote]:
    """
    Drop repeats caused by one event appearing in several captured coupons.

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

