"""Parse result markets from Bet365 homepage sport tabs.

Bet365 regenerates its CSS class names, so nothing here depends on them. In a
``section``, a child holding a ``footer`` is an event row and any other child is
a header. A row is a participants block followed by its price columns
(``span[data-content]``). The header above a row decides its date, which market
it is and how many prices to read:

===============  ==============  =======  ==========
Header           Market          Prices   Taken
===============  ==============  =======  ==========
``1 X 2``        ``1X2``         3        all 3
``1 2``          ``moneyline``   2        all 2
===============  ==============  =======  ==========

Spread/total grids (``Hándicap``, ``Total``, ``Línea de dinero``) are skipped:
they need a line value the schema does not model.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

from bs4 import BeautifulSoup, Tag

from ...common_functions.models import Quote
from .errors import Bet365Error, Bet365ParseError
from .storage import append_quotes

# What: Provider identifier for normalized quotes.
# Use case: Every Bet365 quote is attributed to the source provider.
# Format: Stable lowercase provider slug.
PROVIDER = "bet365"

# What: Market identifier for a three-way result.
# Use case: Normalizes Bet365 headers for home/draw/away prices.
# Format: Stable uppercase market slug.
MARKET_1X2 = "1X2"

# What: Market identifier for a two-way result.
# Use case: Normalizes Bet365 headers for two-way prices.
# Format: Stable lowercase market slug.
MARKET_MONEYLINE = "moneyline"

# What: Selection mapping for three-way result prices.
# Use case: Maps normalized selection identifiers to Bet365 header labels.
# Format: Ordered tuples of (selection identifier, display label).
SELECTIONS_1X2 = (("home", "1"), ("draw", "X"), ("away", "2"))

# What: Selection mapping for two-way result prices.
# Use case: Maps normalized selection identifiers to Bet365 header labels.
# Format: Ordered tuples of (selection identifier, display label).
SELECTIONS_2WAY = (("home", "1"), ("away", "2"))

_GRID_LINE_RESULT_LABEL = "linea de dinero"
_GRID_WIN_RESULT_LABEL = "ganara"
_GRID_COLUMNS = 3
_START_TIME = re.compile(r"\d{1,2}:\d{2}")

# What: Row-footer link labels that are not a competition name.
# Business rule: The footer shows the competition next to these links, and they
# must never be stored as the competition.
# Format: Set of exact Spanish labels.
FOOTER_LINK_LABELS = {"Estadísticas"}

# What: Bet365 tab-name to normalized sport mapping.
# Business rule: Exact tab names map to stable, provider-independent sport identifiers.
# Format: Dict of exact Spanish tab label to lowercase sport slug.
SPORT_BY_TAB = {
    # Football and its competitions
    "Fútbol": "football",
    "La Liga": "football",
    "Premier League": "football",
    "Copa del Rey": "football",
    "Conference League": "football",
    "UEFA Champions League": "football",
    "UEFA Europa League": "football",
    "Fútbol sala": "futsal",
    # Basketball
    "Baloncesto": "basketball",
    "Euroliga": "basketball",
    "Liga ACB": "basketball",
    "NBA": "basketball",
    # Racket sports
    "Tenis": "tennis",
    "Tenis de mesa": "table_tennis",
    "Bádminton": "badminton",
    "Squash": "squash",
    # Throwing / cue sports
    "Dardos": "darts",
    "PDC World Championship": "darts",
    "Snooker": "snooker",
    "Billar": "billiards",
    # Gridiron and other football codes
    "NFL": "american_football",
    "Fútbol americano": "american_football",
    "Fútbol australiano": "australian_football",
    "Rugby": "rugby_union",
    "Rugby League": "rugby_league",
    # Combat sports
    "Boxeo": "boxing",
    "MMA": "mma",
    "Fight Night": "combat_sports",
    "UFC": "mma",
    # Team sports
    "Balonmano": "handball",
    "Voleibol": "volleyball",
    "Hockey": "hockey",
    "Hockey sobre hielo": "ice_hockey",
    "NHL": "ice_hockey",
    "Béisbol": "baseball",
    "Críquet": "cricket",
    "Lacrosse": "lacrosse",
    "Floorball": "floorball",
    "Bandy": "bandy",
    "Deportes gaélicos": "gaelic_sports",
    # Individual and motor sports
    "Golf": "golf",
    "Ciclismo": "cycling",
    "Fórmula 1": "formula_1",
    "Motor": "motorsport",
    "NASCAR": "nascar",
    "Curling": "curling",
    # Racing
    "Caballos": "horse_racing",
    "Galgos": "greyhound_racing",
    # Winter sports
    "Deportes de invierno": "winter_sports",
    "Biatlón": "biathlon",
    "Esquí alpino": "alpine_skiing",
    "Esquí de fondo": "cross_country_skiing",
    "Saltos de esquí": "ski_jumping",
    # Esports
    "eSports": "esports",
    "eSports - Fútbol": "esports_football",
    # Non-sport tabs that still expose result markets
    "Especiales": "specials",
    "Política": "politics",
}

# What: Keyword fallbacks for renamed Bet365 sport tabs.
# Business rule: Recognized sport words take precedence when an exact tab name is unavailable.
# Format: Ordered tuples of lowercase keyword and normalized sport slug.
SPORT_KEYWORDS = (
    ("fútbol sala", "futsal"),
    ("fútbol australiano", "australian_football"),
    ("fútbol americano", "american_football"),
    ("fútbol", "football"),
    ("baloncesto", "basketball"),
    ("tenis de mesa", "table_tennis"),
    ("tenis", "tennis"),
    ("wta", "tennis"),
    ("atp", "tennis"),
    ("balonmano", "handball"),
    ("voleibol", "volleyball"),
    ("hockey sobre hielo", "ice_hockey"),
    ("hockey", "hockey"),
    ("béisbol", "baseball"),
    ("críquet", "cricket"),
    ("rugby", "rugby_union"),
    ("boxeo", "boxing"),
    ("mma", "mma"),
    ("ufc", "mma"),
    ("dardos", "darts"),
    ("ciclismo", "cycling"),
    ("esquí", "winter_sports"),
    ("esports", "esports"),
    ("caballos", "horse_racing"),
    ("galgos", "greyhound_racing"),
)


def resolve_sport(tab_name: str) -> str:
    """
    Map a homepage tab name to a stable sport identifier.

    Parameters
    ----------
    tab_name : str
        Text displayed on the Bet365 homepage tab.

    Returns
    -------
    str
        Stable sport identifier, or a slug derived from the tab name.

    Note
    ----
    Unknown names become a slug rather than a bare ``unknown``, so new sports
    remain distinguishable.
    """
    name = _clean_text(tab_name)
    if not name:
        return "football"
    if name in SPORT_BY_TAB:
        return SPORT_BY_TAB[name]
    lowered = name.lower()
    for keyword, sport in SPORT_KEYWORDS:
        if keyword in lowered:
            return sport
    slug = "-".join(part for part in lowered.replace("/", " ").split() if part)
    return slug or "unknown"


def _clean_text(value: str | None) -> str:
    return " ".join((value or "").split())


def _is_event_row(node: Tag) -> bool:
    """
    Tell an event row from a header inside a section.

    Parameters
    ----------
    node : bs4.element.Tag
        Direct child of a section.

    Returns
    -------
    bool
        True when the node holds the footer every event row has.
    """
    return node.find("footer") is not None


def _row_blocks(row: Tag) -> list[Tag]:
    """
    Split a row into its participants block and price columns.

    Parameters
    ----------
    row : bs4.element.Tag
        Event row.

    Returns
    -------
    list[bs4.element.Tag]
        Participants block first, then one element per price column.
    """
    node = row
    while True:
        blocks = [
            child
            for child in node.find_all(recursive=False)
            if child.name != "footer" and not _is_event_row(child)
        ]
        if len(blocks) != 1:
            return blocks
        node = blocks[0]


def _price_nodes(block: Tag) -> list[Tag]:
    """
    List the price elements of one row block.

    Parameters
    ----------
    block : bs4.element.Tag
        Price column, or the price element itself.

    Returns
    -------
    list[bs4.element.Tag]
        Price elements in display order.
    """
    return [block] if block.has_attr("data-content") else block.select("span[data-content]")


def _market_prices(columns: list[Tag], odds_column: int | None) -> list[Tag]:
    """
    Select the prices that belong to the result market.

    Parameters
    ----------
    columns : list[bs4.element.Tag]
        Row blocks that follow the participants.
    odds_column : int or None
        Result-column index in a grid coupon, or None when every price counts.

    Returns
    -------
    list[bs4.element.Tag]
        Result-market prices; empty when the grid layout is not recognized.
    """
    if odds_column is not None and len(columns) == _GRID_COLUMNS:
        return _price_nodes(columns[odds_column])
    prices = [node for column in columns for node in _price_nodes(column)]
    if odds_column is None:
        return prices
    per_column = len(SELECTIONS_2WAY)
    if len(prices) != _GRID_COLUMNS * per_column:
        return []
    return prices[odds_column * per_column:(odds_column + 1) * per_column]


def _footer_details(row: Tag) -> tuple[str, str | None]:
    """
    Read the competition and start time shown under an event.

    Parameters
    ----------
    row : bs4.element.Tag
        Event row.

    Returns
    -------
    tuple[str, str or None]
        Competition, empty when not shown, and local start time.
    """
    texts = [_clean_text(text) for text in row.footer.stripped_strings]
    start_time = next((text for text in texts if _START_TIME.fullmatch(text)), None)
    spans = [_clean_text(node.get_text()) for node in row.footer.find_all("span")]
    competition = next(
        (text for text in spans if text and text != start_time and text not in FOOTER_LINK_LABELS),
        "",
    )
    return competition, start_time


def _parse_row(
    row: Tag,
    *,
    sport: str,
    market: str,
    selections: tuple[tuple[str, str], ...],
    competition: str,
    date_label: str | None,
    source_url: str,
    captured_at: datetime,
    raw_file: str,
    odds_column: int | None = None,
) -> list[Quote]:
    # No prices at all means the event is not currently offered.
    if not row.select_one("span[data-content]"):
        return []
    participants, *columns = _row_blocks(row)
    names = [_clean_text(node.get_text()) for node in participants.find_all("span")]
    teams = [name for name in names if name]
    if len(teams) != 2:
        raise Bet365ParseError(f"Expected two participants; got {len(teams)}")
    odds_nodes = _market_prices(columns, odds_column)
    if len(odds_nodes) != len(selections):
        return []

    home, away = teams
    row_competition, event_time = _footer_details(row)
    competition = row_competition or competition
    event_name = f"{home} v {away}"
    quotes: list[Quote] = []

    for (selection, fallback_name), node in zip(selections, odds_nodes, strict=True):
        raw_odds = _clean_text(node.get("data-content") or node.get_text())
        try:
            odds = Decimal(raw_odds)
        except InvalidOperation as exc:
            raise Bet365ParseError(f"Invalid decimal odds {raw_odds!r} for {event_name}") from exc
        if not odds.is_finite() or odds <= 1:
            raise Bet365ParseError(f"Out-of-range decimal odds {raw_odds!r} for {event_name}")

        selection_name = home if selection == "home" else away if selection == "away" else fallback_name
        quotes.append(
            Quote(
                provider=PROVIDER,
                sport=sport,
                competition=competition,
                event_name=event_name,
                home_team=home,
                away_team=away,
                event_date_label=date_label,
                event_time_local=event_time,
                market=market,
                selection=selection,
                selection_name=selection_name,
                odds_decimal=odds,
                in_play=False,
                source_url=source_url,
                captured_at=captured_at,
                raw_file=raw_file,
            )
        )
    return quotes


def _header_market(
    labels: list[str],
) -> tuple[str, tuple[tuple[str, str], ...], int | None] | None:
    """
    Classify the rows under a header by its labels.

    Parameters
    ----------
    labels : list[str]
        Header labels in display order.

    Returns
    -------
    tuple[str, tuple[tuple[str, str], ...], int or None] or None
        Market, selections and grid result column (None outside a grid), or
        None when the header is not a result market we model.
    """
    if labels[-3:] == ["1", "X", "2"]:
        return MARKET_1X2, SELECTIONS_1X2, None
    if labels[-2:] == ["1", "2"]:
        return MARKET_MONEYLINE, SELECTIONS_2WAY, None
    return _grid_result_market(labels)


def _normalize_label(value: str) -> str:
    """
    Normalize result-market labels with and without accented characters.

    Parameters
    ----------
    value : str
        Provider label to normalize.

    Returns
    -------
    str
        Lowercase label without Unicode combining marks.
    """
    decomposed = unicodedata.normalize("NFKD", value)
    return "".join(char for char in decomposed if not unicodedata.combining(char)).lower()


def _grid_result_market(labels: list[str]) -> tuple[str, tuple[tuple[str, str], ...], int] | None:
    """
    Find a two-way result column in a grid coupon.

    Parameters
    ----------
    labels : list[str]
        Grid coupon header labels in display order.

    Returns
    -------
    tuple[str, tuple[tuple[str, str], ...], int] or None
        Market, selections and result-column index, or None for unsupported grids.
    """
    if len(labels) < 4:
        return None
    market_labels = [_normalize_label(label) for label in labels[-3:]]
    for index, label in enumerate(market_labels):
        if (
            _GRID_LINE_RESULT_LABEL in label
            or "nea de dinero" in label
            or label.startswith(_GRID_WIN_RESULT_LABEL)
            or label.startswith("ganar")
        ):
            return MARKET_MONEYLINE, SELECTIONS_2WAY, index
    return None


def _rows_with_labels(section: Tag) -> list[tuple[Tag, list[str]]]:
    """
    Pair every event row with the labels of the header above it.

    Parameters
    ----------
    section : bs4.element.Tag
        Homepage section with one header per date.

    Returns
    -------
    list[tuple[bs4.element.Tag, list[str]]]
        Event rows and their header labels; the first label is the date.
    """
    rows: list[tuple[Tag, list[str]]] = []
    labels: list[str] = []
    for child in section.find_all("div", recursive=False):
        if _is_event_row(child):
            rows.append((child, labels))
        else:
            labels = [_clean_text(text) for text in child.stripped_strings]
    return rows


def parse_homepage_markets(
    html: str,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str = "",
) -> list[Quote]:
    """
    Extract result markets from captured homepage sport tabs.

    Parameters
    ----------
    html : str
        Rendered Bet365 homepage HTML.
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
    Bet365ParseError
        If no trustworthy quotes can be extracted or partial malformed events
        are present.

    Note
    ----
    Combined captures mark each pod with ``data-bet365-sport-tab``; plain
    single-pod captures default to football.
    """
    soup = BeautifulSoup(html, "html.parser")
    quotes: list[Quote] = []
    errors: list[str] = []

    for pod in soup.select("[data-spotlight-pod]"):
        heading = pod.find("h2")
        competition = _clean_text(heading.get_text()) if heading else ""
        if not competition:
            continue
        tab_name = _clean_text(pod.get("data-bet365-sport-tab"))
        sport = resolve_sport(tab_name)
        for section in pod.find_all("section"):
            for row, labels in _rows_with_labels(section):
                classified = _header_market(labels)
                if classified is None:
                    continue
                market, selections, odds_column = classified
                try:
                    quotes.extend(
                        _parse_row(
                            row,
                            sport=sport,
                            market=market,
                            selections=selections,
                            competition=competition,
                            date_label=labels[0],
                            source_url=source_url,
                            captured_at=captured_at,
                            raw_file=raw_file,
                            odds_column=odds_column,
                        )
                    )
                except Bet365ParseError as exc:
                    errors.append(str(exc))

    if not quotes:
        detail = f" First error: {errors[0]}" if errors else ""
        raise Bet365ParseError(
            "No result-market quotes found. The homepage may have changed, be "
            f"unavailable, or contain no supported markets.{detail}"
        )
    if errors:
        raise Bet365ParseError(
            f"Refusing partial extraction: {len(errors)} malformed event(s). " + " | ".join(errors[:3])
        )
    return _deduplicate(quotes)


def _deduplicate(quotes: list[Quote]) -> list[Quote]:
    """Drop repeats caused by one event appearing in several homepage tabs."""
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
        Homepage parser callable.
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
    Bet365Error
        If the parser rejects the page.
    """
    try:
        quotes = parser(
            html,
            source_url=source_url,
            captured_at=captured_at,
            raw_file=raw_file,
        )
    except Bet365ParseError as exc:
        suffix = f" {error_hint}" if error_hint else ""
        raise Bet365Error(f"{exc}{suffix}") from exc
    quotes_path = append_quotes(data_dir, quotes, captured_at, output_format)
    return quotes, quotes_path
