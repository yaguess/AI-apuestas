"""Parse DAZN Bet livedoc documents into normalized result-market quotes.

DAZN Bet publishes its sportsbook as small JSON documents pushed over its public
WebSocket service, so a capture holds those documents rather than rendered
markup:

* ``competitions``, naming the competition each event belongs to.
* ``events``, each naming its two participants in side order, its kickoff, and
  whether it is still offered.
* ``markets``, each holding the priced selections of one market of one event.

A result market is recognised by the taxonomy the provider attaches to every
market. ``type`` separates a three-way winner from a two-way one and from
handicaps, draw-no-bet, and combined markets; ``period`` separates the full match
from halves, sets, and maps; ``scoreType`` separates the match score from corners
or tries, which reuse the same winner types. Boxing alone sells a draw-no-bet
market under the plain two-way type, so that one is rejected by its name.

Only offered events that had not started when they were captured are read, and a
market is dropped as a whole when any of its selections is suspended or unpriced.
The capture time travels inside the payload, so parsing a saved capture later
gives the quotes the live run gave.
"""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, NamedTuple
from zoneinfo import ZoneInfo

from ...common_functions.constants import MARKET_1X2, MARKET_MONEYLINE
from ...common_functions.links import event_page_url
from ...common_functions.models import Quote
from ...common_functions.sports import is_sport_of_interest
from .errors import DaznbetError, DaznbetParseError
from .storage import PROVIDER, append_quotes

# What: Timezone the kickoff labels are rendered in.
# Business rule: The documents publish UTC kickoffs while the site quotes a
# Spanish market, so labels must carry the Spanish local time.
# Format: IANA timezone name.
EVENT_TIMEZONE = "Europe/Madrid"

# What: Keys of the capture holding its time and each kind of document.
# Business rule: The capture writes these keys and the parser reads them.
# Format: Lowercase object keys.
CAPTURED_AT_KEY = "captured_at"
COMPETITIONS_SECTION = "competitions"
EVENTS_SECTION = "events"
MARKETS_SECTION = "markets"

# What: Statuses of an event, market, or selection that can be bet on.
# Business rule: A suspended price cannot be taken, so it must not be quoted.
# Format: Uppercase provider status codes.
OFFERED_STATUS = "OFFERED"
TRADABLE_STATUS = "TRADABLE"

# What: Provider market type to the normalized market it represents.
# Business rule: Every other winner type is a draw-no-bet, combined, or partial
# market, for example ``WINNER2D-S-D``, and must not be read as a result.
# Format: Dict of provider taxonomy type to normalized market identifier.
MARKET_BY_TYPE = {
    "WINNER2D": MARKET_1X2,
    "WINNER2": MARKET_MONEYLINE,
    "WINNER2-SO": MARKET_MONEYLINE,
    "MATCH-WINNER2": MARKET_MONEYLINE,
}

# What: Provider periods covering the full match, by normalized market.
# Business rule: A draw only exists in regular time, while a two-way winner may
# include overtime or penalties; halves, sets, and maps use other codes.
# Format: Dict of normalized market identifier to provider period codes.
PERIODS_BY_MARKET = {
    MARKET_1X2: frozenset({"FLGM"}),
    MARKET_MONEYLINE: frozenset({"FLGM", "FLGMOT", "FLGMPEN"}),
}

# What: Provider score types that decide a match.
# Business rule: "Most corners", "most tries", and "most 180s" share the type and
# period of a result, so only scores that decide the match are accepted.
# Format: Uppercase provider codes for points, goals, maps, sets, games, frames,
# and runs.
RESULT_SCORE_TYPES = frozenset({"PT", "GL", "MAP", "ST", "GM", "FRAME", "RUN"})

# What: Text naming a market that returns the stake on a draw.
# Business rule: The boxing draw-no-bet market carries the plain two-way type, so
# its name is the only sign that it is not a moneyline.
# Format: Lowercase Spanish text fragment.
DRAW_NO_BET_TEXT = "sin apuesta"

# What: Selection sides of each result market, in emission order.
# Business rule: The provider labels each selection with its side, which fixes
# the home and away order whatever the order of the document.
# Format: Dict of normalized market to (provider side, selection identifier).
SIDES_BY_MARKET = {
    MARKET_1X2: (("HOME", "home"), ("DRAW", "draw"), ("AWAY", "away")),
    MARKET_MONEYLINE: (("HOME", "home"), ("AWAY", "away")),
}

# What: Selection identifier of the draw and the label it is displayed with.
# Business rule: The normalized quote always shows the draw as this label.
# Format: Lowercase identifier and single-character label.
DRAW_SELECTION = "draw"
DRAW_LABEL = "X"

# What: Provider sport code to normalized sport identifier.
# Business rule: Codes come from the site's own sport list and must map to the
# identifiers shared by every provider. Beach football, 3x3 basketball, and sports
# outside the README are left out on purpose.
# Format: Dict of provider sport code to lowercase sport slug.
SPORT_BY_CODE = {
    "AFB": "american_football",
    "AUSR": "australian_football",
    "BAD": "badminton",
    "BKB": "basketball",
    "BNDY": "bandy",
    "BOX": "boxing",
    "BSB": "baseball",
    "BWLS": "bowling",
    "CHS": "chess",
    "CRC": "cricket",
    "CYC": "cycling",
    "DAR": "darts",
    "DOTA2": "esports",
    "ECS2": "esports",
    "F1": "formula_1",
    "FBL": "football",
    "FLBL": "floorball",
    "FSL": "futsal",
    "GFBL": "gaelic_football",
    "GHLG": "hurling",
    "GHR": "greyhound_racing",
    "GOLF": "golf",
    "HBL": "handball",
    "HKY": "ice_hockey",
    "HR": "horse_racing",
    "LCRS": "lacrosse",
    "LOL": "esports",
    "MMA": "mma",
    "MTRCR": "motorsports",
    "PAD": "padel",
    "PDTNS": "padel",
    "POOL": "billiards",
    "R6": "esports",
    "RGBL": "rugby_league",
    "RGBU": "rugby_union",
    "SNK": "snooker",
    "SQSH": "squash",
    "TBT": "table_tennis",
    "TNS": "tennis",
    "VALO": "esports",
    "VLB": "volleyball",
    "WTPL": "curling",
    "bVLB": "beach_volleyball",
    "eBKB": "ebasket",
    "eFBL": "esports_football",
}

# What: Provider sport code to the sport segment of its match pages.
# Business rule: Match links are only built for sports whose pages were seen on
# the site; a sport without a segment is quoted without a link.
# Format: Dict of provider sport code to URL path segment.
PAGE_SEGMENT_BY_CODE = {
    "AFB": "fútbol-americano",
    "BKB": "baloncesto",
    "BOX": "boxeo",
    "BSB": "béisbol",
    "CRC": "criquet",
    "DAR": "dardos",
    "DOTA2": "deportes-electronicos/dota2",
    "ECS2": "deportes-electronicos/counter-strike",
    "FBL": "futbol",
    "HBL": "balonmano",
    "HKY": "hockey-sobre-hielo",
    "LOL": "deportes-electronicos/league-of-legends",
    "MMA": "mma",
    "RGBL": "liga-de-rugby",
    "RGBU": "rugby-unión",
    "SNK": "snooker",
    "TBT": "tenis-de-mesa",
    "TNS": "tenis",
    "VLB": "voleibol",
    "eBKB": "deportes-electronicos/ebasketball",
    "eFBL": "deportes-electronicos/esoccer",
}

# What: Path of a match page on the public site.
# Business rule: Alerts link straight to the match so a bet is placed quickly.
# Format: Format string with the sport segment, event name slug, and event id.
EVENT_PAGE_PATH = "/es-es/deportes/{segment}/evento/{name}-{event_id}"

# What: Pattern of a football competition played in a shortened format.
# Business rule: The site files small-sided leagues such as "Baller League (2 x 15
# min)" under football, and they are not comparable with an 11-a-side match.
# Format: Regular expression searched in the competition name.
SHORT_FORMAT_PATTERN = re.compile(r"\(\s*\d+\s*x\s*\d+\s*min", re.IGNORECASE)

# What: Provider sport code of football.
# Business rule: Only football is checked for shortened formats; esports leagues
# always announce their match length.
# Format: Uppercase provider sport code.
FOOTBALL_CODE = "FBL"

# What: Spanish weekday abbreviations indexed by ``datetime.weekday``.
# Business rule: The kickoff label is presented to Spanish-speaking users.
# Format: Tuple of three-letter abbreviations, Monday first.
WEEKDAY_LABELS = ("lun", "mar", "mié", "jue", "vie", "sáb", "dom")

# What: Spanish month abbreviations indexed by ``datetime.month - 1``.
# Business rule: The kickoff label is presented to Spanish-speaking users.
# Format: Tuple of three-letter abbreviations.
MONTH_LABELS = ("ene", "feb", "mar", "abr", "may", "jun",
                "jul", "ago", "sep", "oct", "nov", "dic")

Parser = Callable[..., list[Quote]]


class _CaptureContext(NamedTuple):
    """
    Provenance shared by every quote of one capture.

    Parameters
    ----------
    source_url : str
        URL associated with the capture.
    captured_at : datetime
        UTC capture timestamp recorded in the quotes.
    observed_at : datetime
        UTC time the documents were read, used to tell started events apart.
    raw_file : str
        Source capture path.
    """

    source_url: str
    captured_at: datetime
    observed_at: datetime
    raw_file: str


class _EventContext(NamedTuple):
    """
    Metadata shared by every quote of one event.

    Parameters
    ----------
    sport : str
        Stable sport identifier.
    competition : str
        Competition name.
    home : dict[str, Any]
        Home participant document.
    away : dict[str, Any]
        Away participant document.
    kickoff : datetime
        Kickoff in the Spanish timezone.
    event_url : str or None
        Public page of the match.
    """

    sport: str
    competition: str
    home: dict[str, Any]
    away: dict[str, Any]
    kickoff: datetime
    event_url: str | None


def resolve_sport(sport_code: Any) -> str:
    """
    Map a provider sport code to a stable sport identifier.

    Parameters
    ----------
    sport_code : Any
        Provider sport code of the event.

    Returns
    -------
    str
        Stable sport identifier, or the lowercase code when it is unknown.
    """
    code = _clean_text(sport_code)
    return SPORT_BY_CODE.get(code, code.lower())


def parse_captured_events(
    payload: str,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str = "",
) -> list[Quote]:
    """
    Extract result-market quotes from a captured DAZN Bet payload.

    Parameters
    ----------
    payload : str
        JSON text of the captured documents.
    source_url : str
        URL associated with the capture.
    captured_at : datetime
        UTC capture timestamp.
    raw_file : str
        Source capture path.

    Returns
    -------
    list[Quote]
        Normalized result-market quotes, each market fully priced.

    Raises
    ------
    DaznbetParseError
        If no result market can be extracted, or an offered result market cannot
        be read.
    """
    document = _load_document(payload)
    capture = _CaptureContext(
        source_url=source_url,
        captured_at=captured_at,
        observed_at=_parse_time(document.get(CAPTURED_AT_KEY)) or captured_at,
        raw_file=raw_file,
    )
    quotes, errors = _collect_quotes(document, capture)
    if errors:
        raise DaznbetParseError(
            f"Refusing partial extraction: {len(errors)} malformed market(s). "
            + " | ".join(errors[:3])
        )
    if not quotes:
        raise DaznbetParseError(
            "No result-market quotes found. The provider may have changed its "
            "payload shape or be offering no supported markets."
        )
    return quotes


def _load_document(payload: str) -> dict[str, Any]:
    """
    Read the captured payload and check its sections.

    Parameters
    ----------
    payload : str
        JSON text of the captured documents.

    Returns
    -------
    dict[str, Any]
        Capture holding the competition, event, and market documents.

    Raises
    ------
    DaznbetParseError
        If the payload is not JSON or lacks one of its sections.
    """
    try:
        document = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise DaznbetParseError(f"Capture is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise DaznbetParseError("Capture must be a JSON object")
    for section in (COMPETITIONS_SECTION, EVENTS_SECTION, MARKETS_SECTION):
        if not isinstance(document.get(section), dict):
            raise DaznbetParseError(f"Capture must hold a {section!r} mapping")
    return document


def _collect_quotes(
    document: dict[str, Any],
    capture: _CaptureContext,
) -> tuple[list[Quote], list[str]]:
    """
    Build the quotes of every captured market, collecting unreadable ones.

    Parameters
    ----------
    document : dict[str, Any]
        Capture holding the competition, event, and market documents.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    tuple[list[Quote], list[str]]
        Quotes in capture order, and a description of each market that could not
        be read.
    """
    found: dict[tuple[str, str], list[Quote]] = {}
    errors: list[str] = []
    for market_id, kind, market in _result_markets(document):
        key = (str(market.get("eventId")), kind)
        if found.get(key):
            continue
        try:
            found[key] = _market_quotes(market, kind, document, capture)
        except DaznbetParseError as exc:
            errors.append(f"[{market_id}] {exc}")
    return [quote for quotes in found.values() for quote in quotes], errors


def _result_markets(document: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    """
    Select the captured markets that are full-match results.

    Parameters
    ----------
    document : dict[str, Any]
        Capture holding the market documents.

    Returns
    -------
    list[tuple[str, str, dict[str, Any]]]
        Market identifier, normalized market, and document of each result.
    """
    kinds = ((key, _result_kind(market), market) for key, market in document[MARKETS_SECTION].items())
    return [(key, kind, market) for key, kind, market in kinds if kind is not None]


def _result_kind(market: dict[str, Any]) -> str | None:
    """
    Read which full-match result a market is, if any.

    Parameters
    ----------
    market : dict[str, Any]
        One captured market document.

    Returns
    -------
    str or None
        Normalized market identifier, or None when the market is not a result.
    """
    taxonomy = market.get("taxonomy") or {}
    kind = MARKET_BY_TYPE.get(taxonomy.get("type"))
    if kind is None or taxonomy.get("period") not in PERIODS_BY_MARKET[kind]:
        return None
    if taxonomy.get("scoreType") not in RESULT_SCORE_TYPES:
        return None
    if DRAW_NO_BET_TEXT in _clean_text(market.get("name")).lower():
        return None
    return kind


def _market_quotes(
    market: dict[str, Any],
    kind: str,
    document: dict[str, Any],
    capture: _CaptureContext,
) -> list[Quote]:
    """
    Build the quotes of one result market.

    Parameters
    ----------
    market : dict[str, Any]
        One captured market document.
    kind : str
        Normalized market identifier.
    document : dict[str, Any]
        Capture holding the competition and event documents.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    list[Quote]
        One quote per selection in selection order, or an empty list when the
        event or the market cannot be bet on before the match.

    Raises
    ------
    DaznbetParseError
        If the event or the selections do not have the expected shape.
    """
    event = document[EVENTS_SECTION].get(market.get("eventId")) or {}
    competition = document[COMPETITIONS_SECTION].get(event.get("competitionId")) or {}
    if not _is_open(market) or not _is_event_in_scope(event, competition, capture.observed_at):
        return []
    context = _event_context(event, competition, capture.source_url)
    selections = _ordered_selections(market, kind, context)
    prices = [_selection_price(selection) for selection in selections]
    if None in prices:
        return []
    return [
        _build_quote(kind, identifier, price, context, capture)
        for (_side, identifier), price in zip(SIDES_BY_MARKET[kind], prices, strict=True)
    ]


def _is_open(document: dict[str, Any]) -> bool:
    """
    Report whether an event or market document can currently be bet on.

    Parameters
    ----------
    document : dict[str, Any]
        Captured event or market document.

    Returns
    -------
    bool
        True when it is offered and not suspended.
    """
    return (
        document.get("status") == OFFERED_STATUS
        and document.get("tradeStatus") == TRADABLE_STATUS
    )


def _is_event_in_scope(
    event: dict[str, Any],
    competition: dict[str, Any],
    observed_at: datetime,
) -> bool:
    """
    Report whether an event is an open pre-match fixture of a listed sport.

    Parameters
    ----------
    event : dict[str, Any]
        Captured event document, empty when the event was withdrawn.
    competition : dict[str, Any]
        Captured competition document, empty when it has none.
    observed_at : datetime
        UTC time the documents were read.

    Returns
    -------
    bool
        True when the event had not started and belongs to the project's scope.
    """
    if not _is_open(event) or (event.get("actual") or {}).get("startTime"):
        return False
    kickoff = _kickoff(event)
    if kickoff is None or kickoff <= observed_at:
        return False
    if _is_short_format(event, competition):
        return False
    return is_sport_of_interest(resolve_sport(event.get("sportId")))


def _is_short_format(event: dict[str, Any], competition: dict[str, Any]) -> bool:
    """
    Report whether a football event belongs to a shortened-format league.

    Parameters
    ----------
    event : dict[str, Any]
        Captured event document.
    competition : dict[str, Any]
        Captured competition document.

    Returns
    -------
    bool
        True when the competition name announces a shortened match length.
    """
    if event.get("sportId") != FOOTBALL_CODE:
        return False
    return SHORT_FORMAT_PATTERN.search(_clean_text(competition.get("name"))) is not None


def _event_context(
    event: dict[str, Any],
    competition: dict[str, Any],
    source_url: str,
) -> _EventContext:
    """
    Build the metadata shared by every quote of one event.

    Parameters
    ----------
    event : dict[str, Any]
        Captured event document with a readable kickoff.
    competition : dict[str, Any]
        Captured competition document.
    source_url : str
        URL associated with the capture, used to resolve the match page.

    Returns
    -------
    _EventContext
        Metadata shared by the event's quotes.

    Raises
    ------
    DaznbetParseError
        If the event does not name exactly two participants.
    """
    home, away = _participants(event)
    return _EventContext(
        sport=resolve_sport(event.get("sportId")),
        competition=_clean_text(competition.get("name")),
        home=home,
        away=away,
        kickoff=_kickoff(event).astimezone(ZoneInfo(EVENT_TIMEZONE)),
        event_url=event_page_url(source_url, _event_path(event)),
    )


def _participants(event: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    Read the two participants of an event in side order.

    Parameters
    ----------
    event : dict[str, Any]
        Captured event document.

    Returns
    -------
    tuple[dict[str, Any], dict[str, Any]]
        Home and away participant documents.

    Raises
    ------
    DaznbetParseError
        If the event does not name exactly two participants.

    Note
    ----
    Some fights carry no side number; their list order is the order of the event
    name, which is the order the site displays.
    """
    groups = event.get("participants") or [[]]
    participants = [entry for entry in groups[0] if _clean_text(entry.get("name"))]
    if len(participants) != 2:
        raise DaznbetParseError(f"Expected two participants; got {event.get('name')!r}")
    home, away = sorted(participants, key=_participant_side)
    return home, away


def _participant_side(participant: dict[str, Any]) -> int:
    """
    Read the side number of a participant.

    Parameters
    ----------
    participant : dict[str, Any]
        One participant document.

    Returns
    -------
    int
        One for home, two for away, or zero when the provider gives no side.
    """
    return (participant.get("participantTeamData") or {}).get("participantSide") or 0


def _ordered_selections(
    market: dict[str, Any],
    kind: str,
    context: _EventContext,
) -> list[dict[str, Any]]:
    """
    Read the selections of a result market in selection order.

    Parameters
    ----------
    market : dict[str, Any]
        One captured market document.
    kind : str
        Normalized market identifier.
    context : _EventContext
        Metadata of the event the market belongs to.

    Returns
    -------
    list[dict[str, Any]]
        One selection per side of the market.

    Raises
    ------
    DaznbetParseError
        If the sides are not exactly those of the market, or a side names the
        other participant.
    """
    selections = [entry for group in market.get("selections") or [] for entry in group]
    by_side = {selection.get("side"): selection for selection in selections}
    sides = [side for side, _identifier in SIDES_BY_MARKET[kind]]
    if len(selections) != len(sides) or set(by_side) != set(sides):
        raise DaznbetParseError(f"Unexpected selections: {[s.get('side') for s in selections]}")
    if _names_participant(by_side["HOME"], context.away) or _names_participant(
        by_side["AWAY"], context.home
    ):
        raise DaznbetParseError("Selection sides contradict the event participants")
    return [by_side[side] for side in sides]


def _names_participant(selection: dict[str, Any], participant: dict[str, Any]) -> bool:
    """
    Report whether a selection refers to a participant.

    Parameters
    ----------
    selection : dict[str, Any]
        One selection document.
    participant : dict[str, Any]
        One participant document.

    Returns
    -------
    bool
        True when the identifiers match, or the names do when the selection
        carries no participant identifier.
    """
    if selection.get("participantId"):
        return selection["participantId"] == participant.get("id")
    return _clean_text(selection.get("name")) == _clean_text(participant.get("name"))


def _selection_price(selection: dict[str, Any]) -> Decimal | None:
    """
    Read the decimal price of one selection.

    Parameters
    ----------
    selection : dict[str, Any]
        One selection document.

    Returns
    -------
    Decimal or None
        The decimal price, or None when the selection is suspended or carries no
        usable decimal above one.
    """
    if (
        selection.get("status") != OFFERED_STATUS
        or selection.get("tradestatus") != TRADABLE_STATUS
    ):
        return None
    try:
        price = Decimal(str((selection.get("price") or {}).get("dec")))
    except InvalidOperation:
        return None
    return price if price.is_finite() and price > 1 else None


def _build_quote(
    kind: str,
    selection: str,
    price: Decimal,
    context: _EventContext,
    capture: _CaptureContext,
) -> Quote:
    """
    Build the normalized quote of one selection.

    Parameters
    ----------
    kind : str
        Normalized market identifier.
    selection : str
        Normalized selection identifier.
    price : Decimal
        Decimal price of the selection.
    context : _EventContext
        Metadata of the event.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    Quote
        Normalized pre-match quote.
    """
    home_team = _clean_text(context.home["name"])
    away_team = _clean_text(context.away["name"])
    names = {"home": home_team, DRAW_SELECTION: DRAW_LABEL, "away": away_team}
    return Quote(
        provider=PROVIDER,
        sport=context.sport,
        competition=context.competition,
        event_name=f"{home_team} v {away_team}",
        home_team=home_team,
        away_team=away_team,
        event_date_label=_date_label(context.kickoff),
        event_time_local=context.kickoff.strftime("%H:%M"),
        market=kind,
        selection=selection,
        selection_name=names[selection],
        odds_decimal=price,
        in_play=False,
        source_url=capture.source_url,
        captured_at=capture.captured_at,
        raw_file=capture.raw_file,
        event_url=context.event_url,
    )


def _event_path(event: dict[str, Any]) -> str | None:
    """
    Build the path of an event's public page.

    Parameters
    ----------
    event : dict[str, Any]
        Captured event document.

    Returns
    -------
    str or None
        Absolute path of the match page, or None for a sport whose pages are not
        known.

    Note
    ----
    The site finds the match by the identifier that ends the path; the name is
    only descriptive.
    """
    segment = PAGE_SEGMENT_BY_CODE.get(event.get("sportId"))
    event_id = _clean_text(event.get("id")).lower()
    if segment is None or not event_id:
        return None
    return EVENT_PAGE_PATH.format(
        segment=segment, name=_slugify(event.get("name")), event_id=event_id
    )


def _slugify(value: Any) -> str:
    """
    Turn an event name into an unaccented URL segment.

    Parameters
    ----------
    value : Any
        Event name.

    Returns
    -------
    str
        Lowercase hyphen-separated text, or ``evento`` when nothing is left.
    """
    plain = unicodedata.normalize("NFKD", _clean_text(value)).encode("ascii", "ignore").decode()
    return "-".join(re.findall(r"[a-z0-9]+", plain.lower())) or "evento"


def _kickoff(event: dict[str, Any]) -> datetime | None:
    """
    Read the scheduled kickoff of an event.

    Parameters
    ----------
    event : dict[str, Any]
        Captured event document.

    Returns
    -------
    datetime or None
        Timezone-aware kickoff, or None when it is missing or unreadable.
    """
    return _parse_time((event.get("anticipated") or {}).get("startTime"))


def _parse_time(value: Any) -> datetime | None:
    """
    Read an ISO 8601 timestamp that carries its offset.

    Parameters
    ----------
    value : Any
        Timestamp text.

    Returns
    -------
    datetime or None
        Timezone-aware moment, or None when the text is not such a timestamp.
    """
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def _date_label(moment: datetime) -> str:
    """
    Render a local kickoff date as a short label.

    Parameters
    ----------
    moment : datetime
        Kickoff in the Spanish timezone.

    Returns
    -------
    str
        Label such as ``Jue 24 dic``.
    """
    label = f"{WEEKDAY_LABELS[moment.weekday()]} {moment.day} {MONTH_LABELS[moment.month - 1]}"
    return label.capitalize()


def _clean_text(value: Any) -> str:
    """
    Collapse provider text into single-spaced words.

    Parameters
    ----------
    value : Any
        Text to collapse.

    Returns
    -------
    str
        Trimmed text with runs of whitespace collapsed to one space.
    """
    return "" if value is None else " ".join(str(value).split())


def parse_and_store(
    payload: str,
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
    Parse a captured payload into quotes and append them to storage.

    Parameters
    ----------
    payload : str
        Captured provider payload.
    parser : Parser
        Captured-payload parser callable.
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
    DaznbetError
        If the parser rejects the capture.
    """
    try:
        quotes = parser(
            payload,
            source_url=source_url,
            captured_at=captured_at,
            raw_file=raw_file,
        )
    except DaznbetParseError as exc:
        suffix = f" {error_hint}" if error_hint else ""
        raise DaznbetError(f"{exc}{suffix}") from exc
    return quotes, append_quotes(data_dir, quotes, captured_at, output_format)
