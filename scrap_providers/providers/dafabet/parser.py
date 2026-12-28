"""Parse Dafabet pre-match event payloads into normalized result-market quotes.

Dafabet publishes its sportsbook through a private JSON endpoint, so a capture
holds the provider's own event documents rather than rendered markup. One
document carries many events, and each event carries every market the provider
currently prices:

* ``opponents`` names the two participants; their order is home then away.
* ``eventPaths`` is the sport, country, and competition breadcrumb.
* ``markets`` lists the priced markets, each with ordered ``outcomes``.

A result market is recognised by its outcomes rather than by a market id,
because the id changes per sport: the two priced outcomes must name the two
opponents, and a three-way result must also carry a draw in the middle. The
market label must also be a known result label, because side markets such as the
cricket toss name the two opponents too. Every market is published for several
periods (full time, first half, quarters), so the full-match period is selected
from the market's own period metadata.

Only the sports the project is interested in are emitted.

Spread, total, and double-chance markets are skipped: they either carry a line
value the schema does not model, or they are not a result market.
"""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, NamedTuple
from zoneinfo import ZoneInfo

from ...common_functions.constants import (
    MARKET_1X2,
    MARKET_MONEYLINE,
)
from ...common_functions.models import Quote
from ...common_functions.sports import SPORTS_OF_INTEREST, is_sport_of_interest
from .errors import DafabetError, DafabetParseError
from .storage import PROVIDER, append_quotes

# What: Timezone the provider's kickoff labels are expressed in.
# Business rule: Dafabet publishes UTC timestamps while quoting Spanish local
# times, so event times must be rendered in the provider's own market timezone.
# Format: IANA timezone name.
EVENT_TIMEZONE = "Europe/Madrid"

# What: Period operator marking the sport's main period.
# Business rule: The main period always covers the whole match. Halves,
# quarters, and innings carry other operators, but so does regular time in the
# sports whose main period includes overtime.
# Format: Integer period-type operator.
FULL_PERIOD_OP = 1

# What: Period abbreviations covering the match without overtime.
# Business rule: Ice hockey and handball publish their 1X2 under these periods
# with a non-main operator. A three-way result there is the full-match 1X2, but
# a two-way one refunds the draw, so it is not a moneyline.
# Format: Frozenset of uppercase provider period abbreviations.
REGULAR_TIME_PERIODS = frozenset({"FT", "RT", "60", "80"})

# What: Labels of the markets that settle on the match result.
# Business rule: Other markets, such as the cricket toss, also price the two
# participants, so the outcomes alone do not identify a result.
# Format: Frozenset of lowercase provider market labels.
RESULT_MARKET_LABELS = frozenset(
    {"resultado", "h2h", "to win the fight", "to win the bout"}
)

# What: Draw label used by the provider's result markets.
# Business rule: Three-way results are recognised by an outcome labelled with
# this word, which never names a participant.
# Format: Lowercase Spanish label.
DRAW_LABELS = frozenset({"empate"})

# What: Outcome labels that still mean "no goal" rather than a draw.
# Business rule: The first-goal market repeats the two participants around a
# non-draw middle label, so that middle label must not be mistaken for a draw.
# Format: Frozenset of lowercase Spanish labels.
NON_DRAW_MIDDLE_LABELS = frozenset({"sin gol", "sin empate", "ninguno"})

# What: Minimum and maximum outcome counts of a modelled market.
# Business rule: Only a two-way or three-way result fits the schema.
# Format: Inclusive integer bounds on the outcome count.
MIN_OUTCOMES = 2
MAX_OUTCOMES = 3

# What: Dafabet sport code to normalized sport identifier.
# Business rule: The provider exposes its own sport codes, which must map to the
# stable identifiers shared by every provider so quotes stay comparable.
# Format: Dict of uppercase provider sport code to lowercase sport slug.
SPORT_BY_CODE = {
    "FOOT": "football",
    "BASK": "basketball",
    "TENN": "tennis",
    "HAND": "handball",
    "VOLL": "volleyball",
    "ICEH": "ice_hockey",
    "TABL": "table_tennis",
    "BASE": "baseball",
    "CRIC": "cricket",
    "DART": "darts",
    "SNOO": "snooker",
    "RUGU": "rugby_union",
    "RUGL": "rugby_league",
    "AMFB": "american_football",
    "AUSS": "australian_football",
    "BAND": "bandy",
    "FUTS": "futsal",
    "MOTO": "motorsport",
    "LOLS": "esports",
    "POLI": "politics",
}

# What: Sport code whose value covers two distinct sports.
# Business rule: The provider files boxing and mixed martial arts under one
# code, so the sport can only be resolved from the event's own breadcrumb.
# Format: Uppercase provider sport code.
AMBIGUOUS_SPORT_CODE = "BOXI"

# What: Breadcrumb label to normalized sport identifier, for codes that need it.
# Business rule: Resolves the sports the provider collapses into one code.
# Format: Dict of lowercase breadcrumb label to lowercase sport slug.
SPORT_BY_PATH_LABEL = {
    "mma": "mma",
    "boxeo": "boxing",
    "boxeo siguiente": "boxing",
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

# What: Label separator between an event's breadcrumb levels.
# Business rule: The provider splits sport, country, and competition into path
# levels, which read as one competition when joined.
# Format: Space-padded separator string.
COMPETITION_SEPARATOR = " - "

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


def resolve_sport(sport_code: str, path_labels: list[str]) -> str:
    """
    Map a Dafabet sport code to a stable sport identifier.

    Parameters
    ----------
    sport_code : str
        Provider sport code, such as ``FOOT``.
    path_labels : list[str]
        Breadcrumb labels of the event, from sport down to competition.

    Returns
    -------
    str
        Stable sport identifier, or a slug derived from the breadcrumb.

    Note
    ----
    One provider code covers both boxing and mixed martial arts, so that code is
    resolved from the breadcrumb instead. Unknown codes become a slug rather
    than a bare ``unknown``, so a new sport stays distinguishable instead of
    hiding among the rest.
    """
    code = _clean_text(sport_code).upper()
    labels = [_clean_text(label) for label in path_labels]
    if code == AMBIGUOUS_SPORT_CODE:
        return _sport_from_labels(labels)
    if code in SPORT_BY_CODE:
        return SPORT_BY_CODE[code]
    return _slugify(labels[0].lower() if labels else "")


def _sport_from_labels(labels: list[str]) -> str:
    """
    Resolve a sport from an event's breadcrumb alone.

    Parameters
    ----------
    labels : list[str]
        Breadcrumb labels of the event, from sport down to competition.

    Returns
    -------
    str
        The first label naming a known sport, or a slug of the leading label.

    Note
    ----
    Used for the one provider code that covers two sports, and as the fallback
    for a code this module does not know.
    """
    for label in labels:
        mapped = SPORT_BY_PATH_LABEL.get(label.lower())
        if mapped:
            return mapped
    return _slugify(labels[0].lower() if labels else "")


def parse_captured_events(
    payload: str,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str = "",
) -> list[Quote]:
    """
    Extract result-market quotes from a captured Dafabet payload.

    Parameters
    ----------
    payload : str
        JSON text of the captured event documents, keyed by sport id.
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
    DafabetParseError
        If no result market can be extracted, or the payload holds an event
        that cannot be read.
    """
    document = _load_document(payload)
    capture = _CaptureContext(
        source_url=source_url,
        captured_at=captured_at,
        raw_file=raw_file,
    )
    quotes, errors = _collect_quotes(document, capture)
    if not quotes:
        detail = f" First error: {errors[0]}" if errors else ""
        raise DafabetParseError(
            "No result-market quotes found. The provider may have changed its "
            f"payload shape or be offering no supported markets.{detail}"
        )
    if errors:
        raise DafabetParseError(
            f"Refusing partial extraction: {len(errors)} malformed event(s). "
            + " | ".join(errors[:3])
        )
    return _deduplicate(quotes)


def _collect_quotes(
    document: dict[str, list[dict[str, Any]]],
    capture: _CaptureContext,
) -> tuple[list[Quote], list[str]]:
    """
    Build the quotes of every captured event, collecting unreadable ones.

    Parameters
    ----------
    document : dict[str, list[dict[str, Any]]]
        Event documents keyed by the sport id they were captured for.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    tuple[list[Quote], list[str]]
        Quotes in capture order, and a description of each event that could not
        be read.

    Note
    ----
    An unreadable event is reported rather than skipped silently, so a partial
    extraction is never mistaken for a complete one.
    """
    quotes: list[Quote] = []
    errors: list[str] = []
    for sport_id, events in document.items():
        sport_quotes, sport_errors = _sport_quotes(sport_id, events, capture)
        quotes.extend(sport_quotes)
        errors.extend(sport_errors)
    return quotes, errors


def _sport_quotes(
    sport_id: str,
    events: list[dict[str, Any]],
    capture: _CaptureContext,
) -> tuple[list[Quote], list[str]]:
    """
    Build the quotes of every event captured for one sport.

    Parameters
    ----------
    sport_id : str
        Provider sport id the events were captured for.
    events : list[dict[str, Any]]
        Event documents of that sport.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    tuple[list[Quote], list[str]]
        Quotes in capture order, and a description of each event that could not
        be read, labelled with its sport.
    """
    quotes: list[Quote] = []
    errors: list[str] = []
    for event in events:
        try:
            quotes.extend(_event_quotes(event, capture))
        except DafabetParseError as exc:
            errors.append(f"[{sport_id}] {exc}")
    return quotes, errors


def _load_document(payload: str) -> dict[str, list[dict[str, Any]]]:
    """
    Read the captured payload into a sport id to event list mapping.

    Parameters
    ----------
    payload : str
        JSON text of the captured event documents.

    Returns
    -------
    dict[str, list[dict[str, Any]]]
        Event documents keyed by the sport id they were captured for.

    Raises
    ------
    DafabetParseError
        If the payload is not JSON or does not hold a ``sports`` mapping.
    """
    try:
        document = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise DafabetParseError(f"Capture is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise DafabetParseError("Capture must be a JSON object")
    sports = document.get("sports")
    if not isinstance(sports, dict):
        raise DafabetParseError("Capture must hold a 'sports' mapping")
    return sports


def _event_quotes(
    event: dict[str, Any],
    capture: _CaptureContext,
) -> list[Quote]:
    """
    Build the quotes of one event's full-match result markets.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event document.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    list[Quote]
        Quotes for the event's result markets, or an empty list when the event
        offers no fully priced result or its sport is out of scope.

    Raises
    ------
    DafabetParseError
        If an event in scope does not name exactly two participants.
    """
    sport = _event_sport(event)
    if not is_sport_of_interest(sport):
        return []
    home_team, away_team = _participants(event)
    markets = _result_markets(event, home_team, away_team)
    context = _EventContext(
        sport=sport,
        competition=_competition(event),
        event_name=f"{home_team} v {away_team}",
        home_team=home_team,
        away_team=away_team,
        date_label=_date_label(event),
        time_label=_time_label(event),
        source_url=capture.source_url,
        captured_at=capture.captured_at,
        raw_file=capture.raw_file,
    )
    return [quote for market in markets for quote in _market_quotes(market, context)]


def _event_sport(event: dict[str, Any]) -> str:
    """
    Resolve the normalized sport of an event.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event document.

    Returns
    -------
    str
        Stable sport identifier.

    Note
    ----
    The breadcrumb labels are Spanish, so an unknown code is first resolved from
    the English route slug of the sport level, such as ``2100-ice-hockey``.
    """
    code = _clean_text(event.get("sportCode")).upper()
    if code not in SPORT_BY_CODE and code != AMBIGUOUS_SPORT_CODE:
        paths = event.get("eventPaths") or [{}]
        route = _clean_text(paths[0].get("slug")).lower()
        sport = route.partition("-")[2].replace("-", "_")
        if sport in SPORTS_OF_INTEREST:
            return sport
    return resolve_sport(code, _path_labels(event))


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
    DafabetParseError
        If the event does not name exactly two non-empty participants.
    """
    names = [_clean_text(o.get("description")) for o in event.get("opponents") or []]
    if len(names) != 2:
        raise DafabetParseError(
            f"Expected two participants; got {len(names)} in "
            f"{event.get('description')!r}"
        )
    if not all(names):
        raise DafabetParseError(
            f"An event contains an empty participant name: {event.get('description')!r}"
        )
    return names[0], names[1]


def _result_markets(
    event: dict[str, Any],
    home_team: str,
    away_team: str,
) -> list[dict[str, Any]]:
    """
    Select the full-match result markets of an event.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event document.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.

    Returns
    -------
    list[dict[str, Any]]
        The fully priced markets covering the whole match, at most one
        three-way and one two-way result.

    Note
    ----
    The market id differs per sport, so candidates are recognised by their
    labels. When several markets with the same outcomes qualify, the main period
    wins, and then the provider's own order.
    """
    candidates = [
        market
        for market in event.get("markets") or []
        if _is_result_candidate(market, home_team, away_team)
        and _covers_full_match(market)
    ]
    candidates.sort(key=_period_op)
    by_outcomes: dict[int, dict[str, Any]] = {}
    for market in candidates:
        by_outcomes.setdefault(len(market["outcomes"]), market)
    return list(by_outcomes.values())


def _covers_full_match(market: dict[str, Any]) -> bool:
    """
    Report whether a result market settles on the whole match.

    Parameters
    ----------
    market : dict[str, Any]
        One captured result market document.

    Returns
    -------
    bool
        True for a three-way result of the main period or of regular time, and
        for a two-way result of a main period that is not regular time only.
    """
    period = market.get("period") or {}
    regular_time = (
        _clean_text(period.get("fullAbbreviation")).upper() in REGULAR_TIME_PERIODS
    )
    main_period = _period_op(market) == FULL_PERIOD_OP
    if len(market.get("outcomes") or []) == MAX_OUTCOMES:
        return main_period or regular_time
    return main_period and not regular_time


def _is_result_candidate(
    market: dict[str, Any],
    home_team: str,
    away_team: str,
) -> bool:
    """
    Report whether a market is a fully priced result market.

    Parameters
    ----------
    market : dict[str, Any]
        One captured market document.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.

    Returns
    -------
    bool
        True when the market has a result label and two or three priced outcomes
        that name both participants, and carries a draw only when it has three
        outcomes.
    """
    if _clean_text(market.get("description")).lower() not in RESULT_MARKET_LABELS:
        return False
    outcomes = _priced_outcomes(market)
    if outcomes is None:
        return False
    labels = [_clean_text(o.get("description")).lower() for o in outcomes]
    participants = {home_team.lower(), away_team.lower()}
    matched = sum(1 for label in labels if label in participants)
    if len(outcomes) == MAX_OUTCOMES:
        middle = labels[1]
        return matched == 2 and middle in DRAW_LABELS
    return matched == 2 and not any(label in NON_DRAW_MIDDLE_LABELS for label in labels)


def _priced_outcomes(market: dict[str, Any]) -> list[dict[str, Any]] | None:
    """
    Read a market's outcomes when it is completely priced.

    Parameters
    ----------
    market : dict[str, Any]
        One captured market document.

    Returns
    -------
    list[dict[str, Any]] or None
        Outcomes in provider order, or None when the market is not a fully
        priced two- or three-way market.

    Note
    ----
    An outcome without a current price, or one the provider has hidden or
    withdrawn, makes the whole market unusable rather than partial.
    """
    outcomes = sorted(
        market.get("outcomes") or [],
        key=lambda o: o.get("ordinalPosition") or 0,
    )
    if not MIN_OUTCOMES <= len(outcomes) <= MAX_OUTCOMES:
        return None
    if any(o.get("hidden") or o.get("withdrawn") for o in outcomes):
        return None
    if any(_outcome_price(o) is None for o in outcomes):
        return None
    return outcomes


def _outcome_price(outcome: dict[str, Any]) -> Decimal | None:
    """
    Read the current decimal price of one outcome.

    Parameters
    ----------
    outcome : dict[str, Any]
        One captured outcome document.

    Returns
    -------
    Decimal or None
        The current decimal price, or None when it is absent or not a usable
        decimal above one.
    """
    current = ((outcome.get("consolidatedPrice") or {}).get("currentPrice") or {})
    raw = current.get("decimal")
    if raw is None:
        return None
    try:
        price = Decimal(str(raw))
    except InvalidOperation:
        return None
    if not price.is_finite() or price <= 1:
        return None
    return price


def _market_quotes(market: dict[str, Any], context: _EventContext) -> list[Quote]:
    """
    Build the quotes of a three-way or two-way result market.

    Parameters
    ----------
    market : dict[str, Any]
        The selected result market.
    context : _EventContext
        Metadata common to every quote of the event.

    Returns
    -------
    list[Quote]
        One quote per outcome, in provider order.
    """
    outcomes = _priced_outcomes(market) or []
    labels = _result_labels(len(outcomes))
    quotes: list[Quote] = []
    for (selection, fallback_name), outcome in zip(labels, outcomes, strict=True):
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
                market=_market_name(len(outcomes)),
                selection=selection,
                selection_name=fallback_name or _clean_text(outcome.get("description")),
                odds_decimal=_outcome_price(outcome),
                in_play=False,
                source_url=context.source_url,
                captured_at=context.captured_at,
                raw_file=context.raw_file,
            )
        )
    return quotes


def _result_labels(outcome_count: int) -> tuple[tuple[str, str | None], ...]:
    """
    Return the selection identifiers a result market emits.

    Parameters
    ----------
    outcome_count : int
        Number of priced outcomes in the market.

    Returns
    -------
    tuple[tuple[str, str or None], ...]
        Ordered pairs of selection identifier and fixed display name, where the
        draw is displayed as the conventional ``X``.
    """
    if outcome_count == MAX_OUTCOMES:
        return (("home", None), ("draw", "X"), ("away", None))
    return (("home", None), ("away", None))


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
    return MARKET_1X2 if outcome_count == MAX_OUTCOMES else MARKET_MONEYLINE


def _period_op(market: dict[str, Any]) -> int:
    """
    Read the period operator of a market.

    Parameters
    ----------
    market : dict[str, Any]
        One captured market document.

    Returns
    -------
    int
        The period operator, or a large sentinel when the market omits it, so
        undocumented periods sort last.
    """
    period_type = (market.get("period") or {}).get("periodType") or {}
    op = period_type.get("op")
    return op if isinstance(op, int) else 99


def _competition(event: dict[str, Any]) -> str:
    """
    Build the competition name from an event's breadcrumb.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event document.

    Returns
    -------
    str
        Competition name, with the leading sport level omitted because the
        sport is recorded separately.
    """
    labels = [_clean_text(p.get("description")) for p in event.get("eventPaths") or []]
    return COMPETITION_SEPARATOR.join(label for label in labels[1:] if label)


def _path_labels(event: dict[str, Any]) -> list[str]:
    """
    Read an event's breadcrumb labels.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event document.

    Returns
    -------
    list[str]
        Labels from the event's sport down to its competition, with empties
        removed.
    """
    return [
        label
        for label in (
            _clean_text(p.get("description")) for p in event.get("eventPaths") or []
        )
        if label
    ]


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
    raw = event.get("eventDate")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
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
        Label such as ``03:00``, or None when no kickoff is available.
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
    Drop repeated quotes caused by one event appearing in several captures.

    Parameters
    ----------
    quotes : list[Quote]
        Quotes to deduplicate.

    Returns
    -------
    list[Quote]
        Unique quotes in first-seen order.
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
    DafabetError
        If the parser rejects the capture.
    """
    try:
        quotes = parser(
            payload,
            source_url=source_url,
            captured_at=captured_at,
            raw_file=raw_file,
        )
    except DafabetParseError as exc:
        suffix = f" {error_hint}" if error_hint else ""
        raise DafabetError(f"{exc}{suffix}") from exc
    quotes_path = append_quotes(data_dir, quotes, captured_at, output_format)
    return quotes, quotes_path

