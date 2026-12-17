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

from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from bs4 import BeautifulSoup, Tag

from ..models import Quote
from .errors import Bet365ParseError

PROVIDER = "bet365"

MARKET_1X2 = "1X2"
MARKET_MONEYLINE = "moneyline"

SELECTIONS_1X2 = (("home", "1"), ("draw", "X"), ("away", "2"))
SELECTIONS_2WAY = (("home", "1"), ("away", "2"))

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

# Keyword fallbacks for tabs whose display name changes with the event
# (for example "WTA Limoges" is tennis, "Desafío del torneo" is a promotion).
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
    ("golf", "golf"),
    ("ciclismo", "cycling"),
    ("esquí", "winter_sports"),
    ("esports", "esports"),
    ("caballos", "horse_racing"),
    ("galgos", "greyhound_racing"),
)


def resolve_sport(tab_name: str) -> str:
    """Map a homepage tab name to a stable sport identifier.

    Falls back to keyword matching so a renamed competition tab (for example
    ``WTA Limoges``) still resolves to the right sport. Unknown names become a
    slug rather than a bare ``unknown``, so new sports stay distinguishable.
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
) -> list[Quote]:
    teams = [_clean_text(node.get_text()) for node in row.select("span.cpr-d7")]
    odds_nodes = row.select("span[data-content]")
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


def parse_homepage_markets(
    html: str,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str = "",
) -> list[Quote]:
    """Extract result markets from captured homepage sport tabs.

    A combined capture marks each pod with ``data-bet365-sport-tab``. Plain
    single-pod homepage captures remain supported and default to football.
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
            if classified is None:
                continue
            market, selections = classified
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
    return [quote.to_dict() for quote in quotes]
