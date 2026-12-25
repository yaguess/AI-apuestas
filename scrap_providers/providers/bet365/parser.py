"""Parse result markets from Bet365 homepage sport tabs.

Every market shares the same row markup (``div.cpr-07`` with ``span.cpr-d7``
participants and ``span[data-content]`` prices). The section header decides
which market it is and how many prices to read:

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

# What: Bet365 tab-name to normalized sport mapping.
# Business rule: Exact tab names map to stable, provider-independent sport identifiers.
# Format: Dict of exact Spanish tab label to lowercase sport slug.
SPORT_BY_TAB = {
    # Football and its competitions
    "Fútbol": "football",
    "La Liga": "football",
    "Copa del Rey": "football",
    "Conference League": "football",
    "UEFA Champions League": "football",
    "UEFA Europa League": "football",
    "Fútbol sala": "futsal",
    # Basketball
    "Baloncesto": "basketball",
    "Euroliga": "basketball",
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


def _direct_child_rows(section: Tag) -> list[Tag]:
    return [
        child
        for child in section.find_all("div", recursive=False)
        if "cpr-07" in child.get("class", [])
    ]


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
    teams = [_clean_text(node.get_text()) for node in row.select("span.cpr-d7")]
    if odds_column is None:
        odds_nodes = row.select("span[data-content]")
    else:
        columns = row.select("div.cpr-7e")
        if columns:
            odds_nodes = (
                columns[odds_column].select("span[data-content]")
                if odds_column < len(columns)
                else []
            )
        else:
            flat_odds = row.select("span[data-content]")
            odds_per_column = 2
            start = odds_column * odds_per_column
            odds_nodes = flat_odds[start:start + odds_per_column]
    if len(teams) != 2:
        raise Bet365ParseError(f"Expected two participants; got {len(teams)}")
    # Empty prices mean the event is not currently offered.
    if not odds_nodes:
        return []
    if len(odds_nodes) != len(selections):
        return []

    home, away = teams
    if not home or not away:
        raise Bet365ParseError("An event contains an empty participant name")

    row_competition_node = row.select_one("span.cpr-51")
    row_competition = _clean_text(row_competition_node.get_text()) if row_competition_node else ""
    competition = row_competition or competition
    time_node = row.select_one("div.cpr-cd")
    event_time = _clean_text(time_node.get_text()) if time_node else None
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


def _section_market(section: Tag) -> tuple[str, tuple[tuple[str, str], ...]] | None:
    """Classify a section by its header labels.

    Returns the market name and its selections, or ``None`` when the section is
    not a result market we model.
    """
    header = section.select_one("div.cpr-90")
    if not header:
        return None
    labels = [_clean_text(node.get_text()) for node in header.select("span.ccu-a42f35")]
    if labels[-3:] == ["1", "X", "2"]:
        return MARKET_1X2, SELECTIONS_1X2
    if labels[-2:] == ["1", "2"]:
        return MARKET_MONEYLINE, SELECTIONS_2WAY
    return None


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


def _grid_result_market(section: Tag) -> tuple[str, tuple[tuple[str, str], ...], int] | None:
    """
    Find a two-way result column in a grid coupon.

    Parameters
    ----------
    section : bs4.element.Tag
        Homepage section containing a grid coupon.

    Returns
    -------
    tuple[str, tuple[tuple[str, str], ...], int] or None
        Market, selections and result-column index, or None for unsupported grids.
    """
    header = section.select_one("div.cpr-90")
    if not header:
        return None
    labels = [_clean_text(node.get_text()) for node in header.select("span.ccu-a42f35")]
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
            classified = _section_market(section)
            odds_column = None
            if classified is not None:
                market, selections = classified
            else:
                grid = _grid_result_market(section)
                if grid is None:
                    continue
                market, selections, odds_column = grid
            rows = _direct_child_rows(section)
            date_node = section.select_one("span.ccu-a42f35")
            date_label = _clean_text(date_node.get_text()) if date_node else None
            for row in rows:
                try:
                    quotes.extend(
                        _parse_row(
                            row,
                            sport=sport,
                            market=market,
                            selections=selections,
                            competition=competition,
                            date_label=date_label,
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
