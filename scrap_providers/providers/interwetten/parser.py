"""Parse Interwetten competition documents into normalized result-market quotes.

Interwetten publishes its sportsbook through its own JSON endpoint, so a capture
holds the provider's competition documents rather than rendered markup. One
document is one competition and carries:

* ``sport`` and ``league``, naming the sport and the competition the events
  belong to.
* ``events``, each naming the two participants in ``teams`` (or in ``name``), its
  kickoff in ``startFromUtc``, and the single market the provider itself declares
  as ``mainMarket``.

A result market is recognised by the provider's own declaration rather than by
shape alone. ``mainMarket`` is the market the provider promotes for the event,
each outcome carries a ``tip`` code, and the codes of a result are exactly
``1``, ``X``, ``2`` for a three-way result or ``1``, ``2`` for a two-way one.
Outright markets (a competition winner, a tournament winner) reuse
``mainMarket`` but number their runners with a blank tip, so they never match.
The market name must also be one the provider uses for a match result, which
rejects a promotional variant such as a handicap or a "two-goal advantage" offer
even if it were promoted to the main slot.

Event documents are only read while the fixture has not started, every outcome
must carry a decimal price above one, and an event that cannot be read is
reported rather than skipped silently, so a partial extraction is never mistaken
for a complete one.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, NamedTuple
from zoneinfo import ZoneInfo

from ...common_functions.constants import (
    MARKET_1X2,
    MARKET_MONEYLINE,
)
from ...common_functions.models import Quote
from ...common_functions.sports import is_sport_of_interest
from .errors import InterwettenError, InterwettenParseError
from .storage import PROVIDER, append_quotes

# What: Timezone the provider's kickoff labels are rendered in.
# Business rule: The endpoint publishes UTC kickoffs while quoting a Spanish
# market, so event times must be rendered in the provider's own timezone.
# Format: IANA timezone name.
EVENT_TIMEZONE = "Europe/Madrid"

# What: Key of the capture holding the competition documents.
# Business rule: The capture walk writes this key and the parser reads it.
# Format: Lowercase object key.
LEAGUES_SECTION = "leagues"

# What: Tip code the provider gives the home side of a result market.
# Business rule: The code identifies the side independently of the label the
# provider prints on the runner.
# Format: Single-character tip code.
HOME_TIP = "1"

# What: Tip code the provider gives the draw of a three-way result market.
# Business rule: A three-way result carries this code between the two sides,
# while a two-way result does not carry it at all.
# Format: Single-character tip code.
DRAW_TIP = "X"

# What: Tip code the provider gives the away side of a result market.
# Business rule: The code identifies the side independently of the label the
# provider prints on the runner.
# Format: Single-character tip code.
AWAY_TIP = "2"

# What: Tip sequences of the result markets the schema models.
# Business rule: A match result is the only home, draw, and away sequence or the
# only home and away sequence; outright and special markets number their runners
# with a blank tip and therefore never match.
# Format: Tuple of tip-code tuples in selection order.
RESULT_TIP_PATTERNS = (
    (HOME_TIP, DRAW_TIP, AWAY_TIP),
    (HOME_TIP, AWAY_TIP),
)

# What: Market names the provider gives a match result.
# Business rule: Promotional variants are published under other names, so a main
# market carrying any other name is not a match result even when its runners look
# like one.
# Format: Frozenset of lowercase Spanish market names.
RESULT_MARKET_NAMES = frozenset({"partido", "ganador", "ganador (incl. super over)"})

# What: Outcome count of a three-way result market.
# Business rule: Separates the three-way result from the two-way one when a
# quote's market and selections are named.
# Format: Integer outcome count.
THREE_WAY_OUTCOME_COUNT = 3

# What: Display label of the draw selection.
# Business rule: The normalized quote always shows the draw as this conventional
# label, whatever the provider prints on the runner.
# Format: Single-character label.
DRAW_LABEL = "X"

# What: Separator between the two participants in an event name.
# Business rule: The provider names an event ``home - away``, which is the
# fallback used when the event carries no explicit participant block.
# Format: Space-padded separator string.
PARTICIPANT_SEPARATOR = " - "

# What: Interwetten sport id to normalized sport identifier.
# Business rule: The provider exposes numeric sport ids, which must map to the
# stable identifiers shared by every provider so quotes stay comparable.
# Format: Dict of integer provider sport id to lowercase sport slug.
SPORT_BY_ID = {
    10: "football",
    11: "tennis",
    12: "formula_1",
    13: "american_football",
    14: "baseball",
    15: "basketball",
    40: "ice_hockey",
    80: "golf",
    90: "boxing",
    200: "alpine_skiing",
    1001: "ski_jumping",
    1002: "handball",
    1003: "rugby_union",
    1004: "cycling",
    1005: "snooker",
    1012: "volleyball",
    1014: "bandy",
    1015: "table_tennis",
    1016: "darts",
    1020: "water_polo",
    1027: "cricket",
    1034: "australian_football",
    1040: "motorsport",
    1056: "lacrosse",
    1057: "biathlon",
    1076: "mma",
    1090: "cross_country_skiing",
}

# What: Interwetten competition id to the sport its generic sport id hides.
# Business rule: The provider files rugby league and rugby union under the one
# sport id 1003, so the rugby league competitions are told apart by their id:
# Australia NRL, Super League, State of Origin, and RFL Challenge Cup.
# Format: Dict of integer provider competition id to lowercase sport slug.
SPORT_BY_LEAGUE_ID = {
    405395: "rugby_league",
    405396: "rugby_league",
    405746: "rugby_league",
    408209: "rugby_league",
}

# What: Spanish weekday abbreviations indexed by ``datetime.weekday``.
# Business rule: The kickoff label is presented to Spanish-speaking users, and
# ``weekday`` numbers Monday as zero.
# Format: Tuple of three-letter abbreviations.
WEEKDAY_LABELS = ("lun", "mar", "miÃ©", "jue", "vie", "sÃ¡b", "dom")

# What: Spanish month abbreviations indexed by ``datetime.month - 1``.
# Business rule: The kickoff label is presented to Spanish-speaking users.
# Format: Tuple of three-letter abbreviations.
MONTH_LABELS = ("ene", "feb", "mar", "abr", "may", "jun",
                "jul", "ago", "sep", "oct", "nov", "dic")

Parser = Callable[..., list[Quote]]


class _EventContext(NamedTuple):
    """
    Metadata shared by every quote of one event.

    Parameters
    ----------
    sport : str
        Stable sport identifier.
    competition : str
        Competition name.
    event_name : str
        Normalized event name.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.
    date_label : str or None
        Local kickoff date label.
    time_label : str or None
        Local kickoff time label.
    source_url : str
        URL associated with the capture.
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
    date_label: str | None
    time_label: str | None
    source_url: str
    captured_at: datetime
    raw_file: str


class _CaptureContext(NamedTuple):
    """
    Provenance shared by every quote of one capture.

    Parameters
    ----------
    source_url : str
        URL associated with the capture.
    captured_at : datetime
        UTC capture timestamp.
    raw_file : str
        Source capture path.
    """

    source_url: str
    captured_at: datetime
    raw_file: str


def resolve_sport(sport_id: Any, sport_name: str = "") -> str:
    """
    Map an Interwetten sport id to a stable sport identifier.

    Parameters
    ----------
    sport_id : Any
        Provider sport id of the event.
    sport_name : str
        Provider sport name of the competition, used when the id is unknown.

    Returns
    -------
    str
        Stable sport identifier, or a slug derived from the provider name.

    Note
    ----
    An unknown id becomes a slug of the provider's own sport name rather than a
    bare ``unknown``, so a new sport stays distinguishable instead of hiding
    among the rest.
    """
    if isinstance(sport_id, int) and not isinstance(sport_id, bool):
        mapped = SPORT_BY_ID.get(sport_id)
        if mapped:
            return mapped
    return _slugify(_clean_text(sport_name).lower())


def parse_captured_events(
    payload: str,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str = "",
) -> list[Quote]:
    """
    Extract result-market quotes from a captured Interwetten payload.

    Parameters
    ----------
    payload : str
        JSON text of the captured competition documents.
    source_url : str
        URL associated with the capture.
    captured_at : datetime
        UTC capture timestamp.
    raw_file : str
        Source capture path.

    Returns
    -------
    list[Quote]
        Deduplicated normalized result-market quotes, each market fully priced.

    Raises
    ------
    InterwettenParseError
        If no result market can be extracted, or the payload holds a competition
        or an event that cannot be read.
    """
    leagues = _load_document(payload)
    capture = _CaptureContext(
        source_url=source_url,
        captured_at=captured_at,
        raw_file=raw_file,
    )
    quotes, errors = _collect_quotes(leagues, capture)
    if not quotes:
        detail = f" First error: {errors[0]}" if errors else ""
        raise InterwettenParseError(
            "No result-market quotes found. The provider may have changed its "
            f"payload shape or be offering no supported markets.{detail}"
        )
    if errors:
        raise InterwettenParseError(
            f"Refusing partial extraction: {len(errors)} malformed event(s). "
            + " | ".join(errors[:3])
        )
    return _deduplicate(quotes)


def _load_document(payload: str) -> dict[str, Any]:
    """
    Read the captured payload into its competition documents.

    Parameters
    ----------
    payload : str
        JSON text of the captured competition documents.

    Returns
    -------
    dict[str, Any]
        Competition document by provider competition identifier.

    Raises
    ------
    InterwettenParseError
        If the payload is not JSON or does not hold a ``leagues`` mapping.
    """
    try:
        document = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise InterwettenParseError(f"Capture is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise InterwettenParseError("Capture must be a JSON object")
    leagues = document.get(LEAGUES_SECTION)
    if not isinstance(leagues, dict):
        raise InterwettenParseError("Capture must hold a 'leagues' mapping")
    return leagues


def _collect_quotes(
    leagues: dict[str, Any],
    capture: _CaptureContext,
) -> tuple[list[Quote], list[str]]:
    """
    Build the quotes of every captured competition, collecting unreadable ones.

    Parameters
    ----------
    leagues : dict[str, Any]
        Competition documents keyed by provider competition identifier.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    tuple[list[Quote], list[str]]
        Quotes in capture order, and a description of each event that could not
        be read.
    """
    quotes: list[Quote] = []
    errors: list[str] = []
    for league_id, document in leagues.items():
        league_quotes, league_errors = _league_quotes(league_id, document, capture)
        quotes.extend(league_quotes)
        errors.extend(league_errors)
    return quotes, errors


def _league_quotes(
    league_id: str,
    document: Any,
    capture: _CaptureContext,
) -> tuple[list[Quote], list[str]]:
    """
    Build the quotes of every event of one competition.

    Parameters
    ----------
    league_id : str
        Provider competition identifier.
    document : Any
        Captured competition document.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    tuple[list[Quote], list[str]]
        Quotes in capture order, and a description of each event that could not
        be read, labelled with its competition.

    Raises
    ------
    InterwettenParseError
        If the competition document is not an object.
    """
    if not isinstance(document, dict):
        raise InterwettenParseError(f"Competition {league_id} is not a document")
    quotes: list[Quote] = []
    errors: list[str] = []
    for event in document.get("events") or []:
        try:
            quotes.extend(_event_quotes(event, document, capture))
        except InterwettenParseError as exc:
            errors.append(f"[{league_id}] {exc}")
    return quotes, errors


def _event_quotes(
    event: Any,
    document: dict[str, Any],
    capture: _CaptureContext,
) -> list[Quote]:
    """
    Build the quotes of one event's match-result market.

    Parameters
    ----------
    event : Any
        One captured event document.
    document : dict[str, Any]
        Competition document the event belongs to.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    list[Quote]
        Quotes for the event's result market, or an empty list when the event
        offers no fully priced result, has already started, or belongs to a
        sport out of scope.

    Raises
    ------
    InterwettenParseError
        If the event is not an object, or does not name two participants.
    """
    if not isinstance(event, dict):
        raise InterwettenParseError(f"Event is not a document: {event!r}")
    if event.get("isLive") or not is_sport_of_interest(_event_sport(event, document)):
        return []
    outcomes = _result_outcomes(event)
    if outcomes is None:
        return []
    context = _event_context(event, document, capture)
    return _market_quotes(outcomes, context)


def _result_outcomes(event: dict[str, Any]) -> list[dict[str, Any]] | None:
    """
    Read the priced outcomes of an event's match-result market.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event document.

    Returns
    -------
    list[dict[str, Any]] or None
        Outcomes in reading order, or None when the event's main market is not a
        fully priced match result.
    """
    market = event.get("mainMarket") or {}
    if not _is_result_market(market):
        return None
    outcomes = sorted(market.get("outcomes") or [], key=_reading_order)
    if not _is_result_pattern(outcomes):
        return None
    if any(_outcome_price(outcome) is None for outcome in outcomes):
        return None
    return outcomes


def _is_result_market(market: Any) -> bool:
    """
    Report whether a market is the provider's declared match-result market.

    Parameters
    ----------
    market : Any
        One captured market document.

    Returns
    -------
    bool
        True when the provider marks the market as the event's main market and
        names it as a match result.
    """
    if not isinstance(market, dict) or not market.get("isMainMarket"):
        return False
    return _clean_text(market.get("name")).lower() in RESULT_MARKET_NAMES


def _is_result_pattern(outcomes: list[Any]) -> bool:
    """
    Report whether a market's outcomes are a complete result pattern.

    Parameters
    ----------
    outcomes : list[Any]
        Outcomes of the market, in reading order.

    Returns
    -------
    bool
        True when the tip codes name a home win, an optional draw, and an away
        win, and nothing else.
    """
    tips = tuple(_clean_text(outcome.get("tip")) for outcome in outcomes)
    return tips in RESULT_TIP_PATTERNS


def _reading_order(outcome: Any) -> tuple[int, int]:
    """
    Read the position the provider gives an outcome.

    Parameters
    ----------
    outcome : Any
        One captured outcome document.

    Returns
    -------
    tuple[int, int]
        Row and column the outcome is displayed in, zero when undocumented.
    """
    row = outcome.get("row") if isinstance(outcome, dict) else None
    column = outcome.get("column") if isinstance(outcome, dict) else None
    return (
        row if isinstance(row, int) else 0,
        column if isinstance(column, int) else 0,
    )


def _outcome_price(outcome: dict[str, Any]) -> Decimal | None:
    """
    Read the decimal price of one outcome.

    Parameters
    ----------
    outcome : dict[str, Any]
        One captured outcome document.

    Returns
    -------
    Decimal or None
        The decimal price, or None when it is absent or not a usable decimal
        above one.
    """
    raw = outcome.get("odd")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    try:
        price = Decimal(str(raw))
    except InvalidOperation:
        return None
    if not price.is_finite() or price <= 1:
        return None
    return price


def _event_context(
    event: dict[str, Any],
    document: dict[str, Any],
    capture: _CaptureContext,
) -> _EventContext:
    """
    Build the metadata shared by every quote of one event.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event document.
    document : dict[str, Any]
        Competition document the event belongs to.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    _EventContext
        Metadata shared by the event's quotes.

    Raises
    ------
    InterwettenParseError
        If the event does not name exactly two participants.
    """
    home_team, away_team = _participants(event)
    return _EventContext(
        sport=_event_sport(event, document),
        competition=_clean_text(event.get("leagueName")),
        event_name=f"{home_team} v {away_team}",
        home_team=home_team,
        away_team=away_team,
        date_label=_date_label(event),
        time_label=_time_label(event),
        source_url=capture.source_url,
        captured_at=capture.captured_at,
        raw_file=capture.raw_file,
    )


def _participants(event: dict[str, Any]) -> tuple[str, str]:
    """
    Read the two participant names of an event.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event document.

    Returns
    -------
    tuple[str, str]
        Home and away participant names.

    Raises
    ------
    InterwettenParseError
        If the event does not name exactly two non-empty participants.
    """
    teams = event.get("teams") or {}
    home_team = _clean_text(teams.get("playerOne"))
    away_team = _clean_text(teams.get("playerTwo"))
    if home_team and away_team:
        return home_team, away_team
    return _split_name(event)


def _split_name(event: dict[str, Any]) -> tuple[str, str]:
    """
    Read the two participants from an event's own name.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event document.

    Returns
    -------
    tuple[str, str]
        Home and away participant names.

    Raises
    ------
    InterwettenParseError
        If the name is not exactly a home participant and an away participant.
    """
    parts = [
        _clean_text(part)
        for part in _clean_text(event.get("name")).split(PARTICIPANT_SEPARATOR)
    ]
    if len(parts) != 2 or not all(parts):
        raise InterwettenParseError(
            f"Expected two participants; got {event.get('name')!r}"
        )
    return parts[0], parts[1]


def _market_quotes(
    outcomes: list[dict[str, Any]],
    context: _EventContext,
) -> list[Quote]:
    """
    Build the quotes of a three-way or two-way result market.

    Parameters
    ----------
    outcomes : list[dict[str, Any]]
        The market's priced outcomes, in reading order.
    context : _EventContext
        Metadata common to every quote of the event.

    Returns
    -------
    list[Quote]
        One quote per outcome, in selection order.
    """
    market = _market_name(len(outcomes))
    labels = _result_labels(outcomes, context)
    quotes: list[Quote] = []
    for (selection, selection_name), outcome in zip(labels, outcomes, strict=True):
        quotes.append(
            Quote(
                provider=PROVIDER,
                sport=context.sport,
                competition=context.competition,
                event_name=context.event_name,
                home_team=context.home_team,
                away_team=context.away_team,
                event_date_label=context.date_label,
                event_time_local=context.time_label,
                market=market,
                selection=selection,
                selection_name=selection_name,
                odds_decimal=_outcome_price(outcome),
                in_play=False,
                source_url=context.source_url,
                captured_at=context.captured_at,
                raw_file=context.raw_file,
            )
        )
    return quotes


def _result_labels(
    outcomes: list[dict[str, Any]],
    context: _EventContext,
) -> tuple[tuple[str, str], ...]:
    """
    Return the selection identifiers and names a result market emits.

    Parameters
    ----------
    outcomes : list[dict[str, Any]]
        The market's priced outcomes, in reading order.
    context : _EventContext
        Metadata common to every quote of the event.

    Returns
    -------
    tuple[tuple[str, str], ...]
        Ordered pairs of selection identifier and participant name, where the
        draw is displayed as the conventional ``X``.
    """
    if len(outcomes) == THREE_WAY_OUTCOME_COUNT:
        return (
            ("home", context.home_team),
            ("draw", DRAW_LABEL),
            ("away", context.away_team),
        )
    return (("home", context.home_team), ("away", context.away_team))


def _market_name(outcome_count: int) -> str:
    """
    Return the normalized market identifier for a result market.

    Parameters
    ----------
    outcome_count : int
        Number of priced outcomes in the market.

    Returns
    -------
    str
        The two-way or three-way market identifier.
    """
    return MARKET_1X2 if outcome_count == THREE_WAY_OUTCOME_COUNT else MARKET_MONEYLINE


def _event_sport(event: dict[str, Any], document: dict[str, Any]) -> str:
    """
    Read the stable sport identifier of one event.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event document.
    document : dict[str, Any]
        Competition document the event belongs to.

    Returns
    -------
    str
        Sport of the event's competition when its sport id covers several
        sports, or the sport its id or name resolves to.
    """
    return SPORT_BY_LEAGUE_ID.get(event.get("leagueId")) or resolve_sport(
        event.get("sportId"), _sport_name(document)
    )


def _sport_name(document: dict[str, Any]) -> str:
    """
    Read the sport name a competition document declares.

    Parameters
    ----------
    document : dict[str, Any]
        Captured competition document.

    Returns
    -------
    str
        Provider sport name, or an empty string when the document omits it.
    """
    sport = document.get("sport") or {}
    return _clean_text(sport.get("name"))


def _event_local_time(event: dict[str, Any]) -> datetime | None:
    """
    Convert an event's UTC kickoff to the provider's local timezone.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event document.

    Returns
    -------
    datetime or None
        The kickoff in the provider's own market timezone, or None when the
        timestamp is missing or unreadable.
    """
    raw = event.get("startFromUtc")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    try:
        return moment.astimezone(ZoneInfo(EVENT_TIMEZONE))
    except (KeyError, ValueError):
        return None


def _date_label(event: dict[str, Any]) -> str | None:
    """
    Read the local kickoff date as a short label.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event document.

    Returns
    -------
    str or None
        Label such as ``Jue 24 dic``, or None when no kickoff is available.
    """
    moment = _event_local_time(event)
    if moment is None:
        return None
    label = f"{WEEKDAY_LABELS[moment.weekday()]} {moment.day} {MONTH_LABELS[moment.month - 1]}"
    return label.capitalize()


def _time_label(event: dict[str, Any]) -> str | None:
    """
    Read the local kickoff time as a short label.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event document.

    Returns
    -------
    str or None
        Label such as ``18:45``, or None when no kickoff is available.
    """
    moment = _event_local_time(event)
    return moment.strftime("%H:%M") if moment else None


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
    if value is None:
        return ""
    return " ".join(str(value).split())


def _slugify(value: str) -> str:
    """
    Turn free text into a slug suitable for a sport identifier.

    Parameters
    ----------
    value : str
        Text to slugify.

    Returns
    -------
    str
        Lowercase hyphen-separated slug, or ``unknown`` when nothing is left.
    """
    slug = "-".join(part for part in value.replace("/", " ").split() if part)
    return slug or "unknown"


def _deduplicate(quotes: list[Quote]) -> list[Quote]:
    """
    Drop repeated quotes caused by one event appearing in several competitions.

    Parameters
    ----------
    quotes : list[Quote]
        Quotes to deduplicate.

    Returns
    -------
    list[Quote]
        Unique quotes in first-seen order.

    Note
    ----
    The kickoff is part of the identity because the provider lists two distinct
    fixtures between the same participants, such as a league and a cup tie, under
    the same event name.
    """
    seen: set[tuple[str, ...]] = set()
    unique: list[Quote] = []
    for quote in quotes:
        key = (
            quote.sport,
            quote.event_name,
            quote.market,
            quote.selection,
            str(quote.event_date_label),
            str(quote.event_time_local),
        )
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
    InterwettenError
        If the parser rejects the capture.
    """
    try:
        quotes = parser(
            payload,
            source_url=source_url,
            captured_at=captured_at,
            raw_file=raw_file,
        )
    except InterwettenParseError as exc:
        suffix = f" {error_hint}" if error_hint else ""
        raise InterwettenError(f"{exc}{suffix}") from exc
    quotes_path = append_quotes(data_dir, quotes, captured_at, output_format)
    return quotes, quotes_path

