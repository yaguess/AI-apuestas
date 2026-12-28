"""Parse William Hill pre-match coupon payloads into normalized result quotes.

William Hill serves its sportsbook as a single-page application whose coupon
prices arrive as one JSON document per sport from the provider's own endpoint.
The document groups events by competition, and each event carries the markets
the coupon currently prices:

* the event ``name`` joins its two participants with a subscript-minus
  separator, home first.
* each market names the market type it belongs to through
  ``marketGroupNameToken``, which is how the provider distinguishes its
  full-match result market from the promotions built on top of it.
* each market lists ordered ``selections`` carrying a fractional price as a
  numerator and denominator, and a football-result letter for the result
  markets.

A result market is recognised by its market-type token rather than by its
market id, because the id changes per event: only the tokens listed in
``RESULT_MARKET_TOKENS`` are the provider's own full-match result markets. The
structure then has to agree: two or three selections, ordered home, draw, away,
every one of them priced and live, and no line. The promotion William Hill Spain
attaches to the same coupon -- "Ganador del Partido - 2 goles de ventaja", whose
bets also win when the backed side takes a two-goal lead -- carries the token
``|90 Minutes - 2 Up - Spain|`` and is therefore never read as a result.

Spread, total, double-chance, and outright markets are skipped: they either
carry a line the schema does not model, or they are not a result market.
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
from ...common_functions.sports import is_sport_of_interest
from .errors import WilliamhillError, WilliamhillParseError
from .storage import PROVIDER, append_quotes

# What: Timezone the provider's coupon times are expressed in.
# Business rule: William Hill publishes UTC kickoffs while quoting Spanish local
# times, so event times must be rendered in the provider's own market timezone.
# Format: IANA timezone name.
EVENT_TIMEZONE = "Europe/Madrid"

# What: Key of a capture holding the documents of the sports it walked.
# Business rule: The capture is a list so the order the coupons were visited in
# is preserved and auditable.
# Format: Lowercase object key.
SPORTS_SECTION = "sports"

# What: Field naming the provider sport a captured document belongs to.
# Business rule: The result market of a sport is only recognised together with
# the sport it was captured for, so every entry carries its own sport id.
# Format: Lowercase camel-case object key.
SPORT_ID_FIELD = "sportId"

# What: Field holding the coupon URL a document was captured from.
# Business rule: Records which route produced the document, so a capture stays
# auditable without re-running the walk.
# Format: Lowercase camel-case object key.
COUPON_URL_FIELD = "couponUrl"

# What: Field holding the provider's own payload of one sport.
# Business rule: The provider document is stored verbatim, so parsing replays
# the provider's data rather than a re-rendered page.
# Format: Lowercase object key.
DOCUMENT_FIELD = "document"

# What: Key holding the competitions of a provider sport document.
# Business rule: Events are grouped by competition, which is the competition
# name every quote of the group is labelled with.
# Format: Lowercase object key.
COMPETITIONS_KEY = "competitions"

# What: Key holding the events of a competition.
# Business rule: Every event documents exactly one fixture.
# Format: Lowercase object key.
EVENTS_KEY = "events"

# What: Key holding the markets the provider prices for an event.
# Business rule: The result market is selected among them.
# Format: Lowercase object key.
MARKETS_KEY = "markets"

# What: Key holding the priced selections of a market.
# Business rule: A market is only usable when every one of its selections is
# priced, so the selections decide whether a market can be read at all.
# Format: Lowercase object key.
SELECTIONS_KEY = "selections"

# What: Field naming the market type a market belongs to.
# Business rule: This token is what identifies the provider's full-match result
# market, and what separates it from the promotions built on top of it.
# Format: Lowercase camel-case object key.
MARKET_TOKEN_FIELD = "marketGroupNameToken"

# What: Field holding the publication status of a market.
# Business rule: Only a market the provider currently offers may be read.
# Format: Lowercase object key.
MARKET_STATUS_FIELD = "status"

# What: Status value of a market the provider currently offers.
# Business rule: A settled, suspended, or withdrawn market is skipped entirely.
# Format: Single uppercase status letter.
MARKET_STATUS_OPEN = "A"

# What: Field holding the line value of a market.
# Business rule: A result market carries no line, so any market with a line is
# a handicap or a total and is skipped.
# Format: Lowercase camel-case object key.
MARKET_LINE_FIELD = "hcapValue"

# What: Field holding the football-result letter of a selection.
# Business rule: The result market is the one whose selections read home, then
# the draw of a three-way result, then away, whatever order the provider lists
# them in.
# Format: Lowercase camel-case object key.
SELECTION_RESULT_FIELD = "fbResult"

# What: Field holding the display name of a selection.
# Business rule: A result selection names one of the two participants, or the
# draw, which is how the market is tied to its event.
# Format: Lowercase object key.
SELECTION_NAME_FIELD = "name"

# What: Field holding the numerator of a selection's fractional price.
# Business rule: The provider quotes fractional odds, which are converted to
# decimal odds before storage.
# Format: Lowercase camel-case object key.
SELECTION_PRICE_NUM_FIELD = "currentPriceNum"

# What: Field holding the denominator of a selection's fractional price.
# Business rule: The provider quotes fractional odds, which are converted to
# decimal odds before storage.
# Format: Lowercase camel-case object key.
SELECTION_PRICE_DEN_FIELD = "currentPriceDen"

# What: Field reporting whether a selection is still offered.
# Business rule: A withdrawn selection makes its whole market unusable.
# Format: Lowercase object key.
SELECTION_ACTIVE_FIELD = "active"

# What: Field reporting whether a selection is displayed on the coupon.
# Business rule: A hidden selection makes its whole market unusable.
# Format: Lowercase object key.
SELECTION_DISPLAYED_FIELD = "displayed"

# What: Field holding the publication status of a selection.
# Business rule: A suspended selection makes its whole market unusable.
# Format: Lowercase object key.
SELECTION_STATUS_FIELD = "status"

# What: Field holding the display name of an event.
# Business rule: The event name carries both participants, which the result
# market is validated against.
# Format: Lowercase object key.
EVENT_NAME_FIELD = "name"

# What: Field holding the UTC kickoff of an event.
# Business rule: The kickoff is rendered in the provider's own market timezone.
# Format: Lowercase camel-case object key.
EVENT_START_FIELD = "startDateTime"

# What: Field holding the lifecycle state of an event.
# Business rule: Only a pre-match event is captured, so an in-play event never
# contributes a quote.
# Format: Lowercase object key.
EVENT_STATE_FIELD = "state"

# What: State value of an event that has not started.
# Business rule: The coupon also lists in-play events, which the schema does not
# model as pre-match prices.
# Format: Two uppercase state letters.
EVENT_STATE_PRE_MATCH = "PM"

# What: Field holding the display name of a competition.
# Business rule: The competition name labels every quote of its events.
# Format: Lowercase object key.
COMPETITION_NAME_FIELD = "name"

# What: Separator the provider puts between an away and a home participant.
# Business rule: American football names its fixtures the way the sport is read
# in the United States, away first, while every other sport names the home
# participant first; the separator is what tells the two orders apart.
# Format: Single-character separator.
AWAY_FIRST_SEPARATOR = "@"

# What: Separators the provider puts between the two participants of an event.
# Business rule: The event name is the only place both participants are named,
# so it is split on whichever separator the sport uses.
# Format: Tuple of single-character separators.
EVENT_NAME_SEPARATORS = ("\u208b", AWAY_FIRST_SEPARATOR)

# What: Football-result letter of the home selection.
# Business rule: Fixes the first position of a result market.
# Format: Single uppercase letter.
FB_RESULT_HOME = "H"

# What: Football-result letter of the draw selection.
# Business rule: Fixes the middle position of a three-way result market.
# Format: Single uppercase letter.
FB_RESULT_DRAW = "D"

# What: Football-result letter of the away selection.
# Business rule: Fixes the last position of a result market.
# Format: Single uppercase letter.
FB_RESULT_AWAY = "A"

# What: Order the result letters of a market read in.
# Business rule: The schema emits the home selection first, then the draw of a
# three-way result, then away, whatever order the provider lists them in.
# Format: Tuple of result letters, home first.
RESULT_ORDER = (FB_RESULT_HOME, FB_RESULT_DRAW, FB_RESULT_AWAY)

# What: Result-letter sets a result market may carry.
# Business rule: Only a two-way result or a three-way result with a draw is
# modelled, so any other set of letters is not a result market. The letters
# themselves decide the order, because American football lists the away side
# first while every other sport lists the home side first.
# Format: Frozenset of frozensets of result letters.
RESULT_LETTER_SETS = frozenset(
    {
        frozenset({FB_RESULT_HOME, FB_RESULT_AWAY}),
        frozenset({FB_RESULT_HOME, FB_RESULT_DRAW, FB_RESULT_AWAY}),
    }
)

# What: Draw labels used by the provider's result markets.
# Business rule: A three-way result is recognised by a middle selection
# labelled with one of these words, which never names a participant.
# Format: Frozenset of lowercase labels.
DRAW_LABELS = frozenset({"empate", "x", "tie"})

# What: Display name emitted for the draw selection.
# Business rule: The schema displays the draw as the conventional ``X``.
# Format: Single uppercase letter.
DRAW_SELECTION_NAME = "X"

# What: Market-type tokens of the provider's full-match result markets.
# Business rule: The provider prices promotions that look like a result but
# settle differently -- the Spanish two-goal-advantage coupon, the enhanced-odds
# coupon, and every in-play variant -- so only these tokens may be read as a
# result. A token this module does not know is skipped rather than guessed.
# Format: Frozenset of provider market-type tokens.
RESULT_MARKET_TOKENS = frozenset(
    {
        "|Ganador del partido|",
        "|Match Betting|",
        "|Match Betting (2-Way)|",
        "|Money Line|",
        "|Bout Betting|",
    }
)

# What: Minimum and maximum selection counts of a modelled market.
# Business rule: Only a two-way or three-way result fits the schema.
# Format: Inclusive integer bounds on the selection count.
MIN_RESULT_SELECTIONS = 2
MAX_RESULT_SELECTIONS = 3

# What: William Hill sport id to normalized sport identifier.
# Business rule: The provider exposes its own sport ids, which must map to the
# stable identifiers shared by every provider so quotes stay comparable.
# Format: Dict of uppercase provider sport id to lowercase sport slug.
SPORT_BY_ID = {
    "OB_SP1": "american_football",
    "OB_SP2": "baseball",
    "OB_SP5": "boxing",
    "OB_SP6": "cricket",
    "OB_SP8": "darts",
    "OB_SP9": "football",
    "OB_SP10": "gaelic_football",
    "OB_SP11": "golf",
    "OB_SP12": "handball",
    "OB_SP13": "hurling",
    "OB_SP21": "rugby_league",
    "OB_SP22": "rugby_union",
    "OB_SP23": "snooker",
    "OB_SP24": "tennis",
    "OB_SP25": "mma",
    "OB_SP26": "ice_hockey",
    "OB_SP27": "basketball",
    "OB_SP30": "volleyball",
    "OB_SP37": "australian_football",
    "OB_SP45": "futsal",
    "OB_SP56": "table_tennis",
    "OB_SP87": "esports",
}

# What: Spanish weekday abbreviations indexed by ``datetime.weekday``.
# Business rule: The kickoff label is presented to Spanish-speaking users, and
# ``weekday`` numbers Monday as zero.
# Format: Tuple of three-letter abbreviations.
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
        UTC capture timestamp.
    raw_file : str
        Source capture path.
    """

    source_url: str
    captured_at: datetime
    raw_file: str


class _CompetitionContext(NamedTuple):
    """
    Metadata shared by every quote of one competition.

    Parameters
    ----------
    sport : str
        Stable sport identifier.
    competition : str
        Competition name.
    capture : _CaptureContext
        Provenance of the capture.
    """

    sport: str
    competition: str
    capture: _CaptureContext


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


def resolve_sport(sport_id: str) -> str:
    """
    Map a William Hill sport id to a stable sport identifier.

    Parameters
    ----------
    sport_id : str
        Provider sport id taken from a captured coupon request.

    Returns
    -------
    str
        Stable sport identifier, or a slug derived from the sport id.

    Note
    ----
    A sport id this module does not know becomes a slug rather than a bare
    ``unknown``, so a new sport stays distinguishable instead of hiding among
    the rest.
    """
    code = _clean_text(sport_id).upper()
    if code in SPORT_BY_ID:
        return SPORT_BY_ID[code]
    return _slugify(code)


def parse_captured_events(
    payload: str,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str = "",
) -> list[Quote]:
    """
    Extract result-market quotes from a captured William Hill payload.

    Parameters
    ----------
    payload : str
        JSON text of the captured sport documents.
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
    WilliamhillParseError
        If no result market can be extracted, or the payload holds a sport or
        event that cannot be read.
    """
    sports = _load_document(payload)
    capture = _CaptureContext(
        source_url=source_url,
        captured_at=captured_at,
        raw_file=raw_file,
    )
    quotes, errors = _collect_quotes(sports, capture)
    if not quotes:
        detail = f" First error: {errors[0]}" if errors else ""
        raise WilliamhillParseError(
            "No result-market quotes found. The provider may have changed its "
            f"payload shape or be offering no supported markets.{detail}"
        )
    if errors:
        raise WilliamhillParseError(
            f"Refusing partial extraction: {len(errors)} unusable entry(ies). "
            + " | ".join(errors[:3])
        )
    return _deduplicate(quotes)


def _load_document(payload: str) -> list[Any]:
    """
    Read the captured payload into the sport entries it holds.

    Parameters
    ----------
    payload : str
        JSON text of the capture.

    Returns
    -------
    list[Any]
        Captured sport entries, in the order the coupons were visited.

    Raises
    ------
    WilliamhillParseError
        If the payload is not JSON, is not an object, or does not hold a
        ``sports`` list.
    """
    try:
        document = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise WilliamhillParseError(f"Capture is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise WilliamhillParseError("Capture must be a JSON object")
    sports = document.get(SPORTS_SECTION)
    if not isinstance(sports, list):
        raise WilliamhillParseError(f"Capture must hold a '{SPORTS_SECTION}' list")
    return sports


def _collect_quotes(
    sports: list[Any],
    capture: _CaptureContext,
) -> tuple[list[Quote], list[str]]:
    """
    Build the quotes of every captured sport, collecting unreadable ones.

    Parameters
    ----------
    sports : list[Any]
        Captured sport entries.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    tuple[list[Quote], list[str]]
        Quotes in capture order, and a description of each sport that could not
        be read.

    Note
    ----
    An unreadable sport is reported rather than skipped silently, so a partial
    extraction is never mistaken for a complete one.
    """
    quotes: list[Quote] = []
    errors: list[str] = []
    for entry in sports:
        try:
            sport_quotes, sport_errors = _sport_quotes(entry, capture)
        except WilliamhillParseError as exc:
            errors.append(str(exc))
            continue
        quotes.extend(sport_quotes)
        errors.extend(sport_errors)
    return quotes, errors


def _sport_quotes(
    entry: Any,
    capture: _CaptureContext,
) -> tuple[list[Quote], list[str]]:
    """
    Build the quotes of every competition of one captured sport.

    Parameters
    ----------
    entry : Any
        One captured sport entry.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    tuple[list[Quote], list[str]]
        Quotes in capture order, and a description of each event that could not
        be read, labelled with its sport. Both are empty for a sport the
        project is not interested in.

    Raises
    ------
    WilliamhillParseError
        If the entry does not name a sport and hold a document.
    """
    sport_id, document = _sport_document(entry)
    sport = resolve_sport(sport_id)
    if not is_sport_of_interest(sport):
        return [], []
    context = _CompetitionContext(
        sport=sport,
        competition="",
        capture=capture,
    )
    quotes: list[Quote] = []
    errors: list[str] = []
    for competition in document.get(COMPETITIONS_KEY) or []:
        competition_quotes, competition_errors = _competition_quotes(
            competition,
            context,
        )
        quotes.extend(competition_quotes)
        errors.extend(competition_errors)
    return quotes, errors


def _sport_document(entry: Any) -> tuple[str, dict[str, Any]]:
    """
    Read the sport id and provider document of one captured entry.

    Parameters
    ----------
    entry : Any
        One captured sport entry.

    Returns
    -------
    tuple[str, dict[str, Any]]
        Provider sport id and the provider document captured for it.

    Raises
    ------
    WilliamhillParseError
        If the entry is not an object, or does not name a sport and hold a
        document.
    """
    if not isinstance(entry, dict):
        raise WilliamhillParseError("Every captured sport must be an object")
    sport_id = _clean_text(entry.get(SPORT_ID_FIELD))
    document = entry.get(DOCUMENT_FIELD)
    if not sport_id or not isinstance(document, dict):
        raise WilliamhillParseError(
            f"Captured sport {sport_id or '<unnamed>'!r} must name its sport id "
            "and hold a provider document"
        )
    return sport_id, document


def _competition_quotes(
    competition: Any,
    context: _CompetitionContext,
) -> tuple[list[Quote], list[str]]:
    """
    Build the quotes of every event of one competition.

    Parameters
    ----------
    competition : Any
        One captured competition.
    context : _CompetitionContext
        Metadata of the sport the competition belongs to.

    Returns
    -------
    tuple[list[Quote], list[str]]
        Quotes in capture order, and a description of each event that could not
        be read, labelled with its sport.
    """
    if not isinstance(competition, dict):
        return [], [f"[{context.sport}] A competition is not an object"]
    named = context._replace(
        competition=_clean_text(competition.get(COMPETITION_NAME_FIELD))
    )
    quotes: list[Quote] = []
    errors: list[str] = []
    for event in competition.get(EVENTS_KEY) or []:
        try:
            quotes.extend(_event_quotes(event, named))
        except WilliamhillParseError as exc:
            errors.append(f"[{context.sport}] {exc}")
    return quotes, errors


def _event_quotes(event: Any, context: _CompetitionContext) -> list[Quote]:
    """
    Build the quotes of one event's full-match result markets.

    Parameters
    ----------
    event : Any
        One captured event.
    context : _CompetitionContext
        Metadata of the competition the event belongs to.

    Returns
    -------
    list[Quote]
        Quotes for the event's result markets, or an empty list when the event
        is not pre-match or offers no fully priced result.

    Raises
    ------
    WilliamhillParseError
        If the event offers a result market but does not name exactly two
        participants.

    Note
    ----
    An event the provider prices no result market for -- an outright such as a
    tournament winner, for instance -- names no two participants and is skipped
    before its name is read.
    """
    if not isinstance(event, dict) or event.get(EVENT_STATE_FIELD) != EVENT_STATE_PRE_MATCH:
        return []
    candidates = _result_candidates(event)
    if not candidates:
        return []
    home_team, away_team = _participants(event)
    event_context = _event_context(event, context, home_team, away_team)
    return [
        quote
        for market in _named_result_markets(candidates, home_team, away_team)
        for quote in _market_quotes(market, event_context)
    ]


def _result_candidates(event: dict[str, Any]) -> list[Any]:
    """
    Read the markets of an event that carry a result-market token.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event.

    Returns
    -------
    list[Any]
        Markets whose token is a full-match result token, in provider order.
    """
    return [
        market
        for market in event.get(MARKETS_KEY) or []
        if _carries_result_token(market)
    ]


def _carries_result_token(market: Any) -> bool:
    """
    Report whether a market carries a full-match result token.

    Parameters
    ----------
    market : Any
        One captured market of an event.

    Returns
    -------
    bool
        True when the market is an object whose market-type token is one of the
        provider's result tokens.
    """
    return (
        isinstance(market, dict)
        and market.get(MARKET_TOKEN_FIELD) in RESULT_MARKET_TOKENS
    )


def _named_result_markets(
    candidates: list[Any],
    home_team: str,
    away_team: str,
) -> list[dict[str, Any]]:
    """
    Select the candidates that are a fully priced result of these participants.

    Parameters
    ----------
    candidates : list[Any]
        Markets of one event that carry a result-market token.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.

    Returns
    -------
    list[dict[str, Any]]
        Fully priced result markets in provider order, at most one three-way
        and one two-way.

    Note
    ----
    When several markets with the same outcomes qualify, the first one the
    provider lists wins.
    """
    by_outcomes: dict[int, dict[str, Any]] = {}
    for market in candidates:
        if _is_result_market(market, home_team, away_team):
            by_outcomes.setdefault(len(market[SELECTIONS_KEY]), market)
    return list(by_outcomes.values())


def _event_context(
    event: dict[str, Any],
    context: _CompetitionContext,
    home_team: str,
    away_team: str,
) -> _EventContext:
    """
    Assemble the metadata of one event.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event.
    context : _CompetitionContext
        Metadata of the competition the event belongs to.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.

    Returns
    -------
    _EventContext
        Metadata common to every quote of the event.
    """
    moment = _event_local_time(event)
    return _EventContext(
        sport=context.sport,
        competition=context.competition,
        event_name=f"{home_team} v {away_team}",
        home_team=home_team,
        away_team=away_team,
        date_label=_date_label(moment),
        time_label=_time_label(moment),
        source_url=context.capture.source_url,
        captured_at=context.capture.captured_at,
        raw_file=context.capture.raw_file,
    )


def _participants(event: dict[str, Any]) -> tuple[str, str]:
    """
    Read the two participant names of an event.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event.

    Returns
    -------
    tuple[str, str]
        Home and away participant names.

    Raises
    ------
    WilliamhillParseError
        If the event name does not hold exactly two non-empty participants.
    """
    name = _clean_text(event.get(EVENT_NAME_FIELD))
    parts = _split_participants(name)
    if len(parts) != 2 or not all(parts):
        raise WilliamhillParseError(
            f"Expected two participants in the event name; got {name!r}"
        )
    return parts[0], parts[1]


def _split_participants(name: str) -> list[str]:
    """
    Split an event name into its participant names, home first.

    Parameters
    ----------
    name : str
        Cleaned event name.

    Returns
    -------
    list[str]
        Cleaned participant names, or an empty list when the name carries no
        separator the provider uses between participants.

    Note
    ----
    American football names its fixtures away first, so the two names are
    reversed for that separator; every other sport already names the home
    participant first.
    """
    for separator in EVENT_NAME_SEPARATORS:
        if separator not in name:
            continue
        parts = [_clean_text(part) for part in name.split(separator)]
        return list(reversed(parts)) if separator == AWAY_FIRST_SEPARATOR else parts
    return []


def _is_result_market(
    market: Any,
    home_team: str,
    away_team: str,
) -> bool:
    """
    Report whether a market is a fully priced full-match result market.

    Parameters
    ----------
    market : Any
        One captured market of an event.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.

    Returns
    -------
    bool
        True when the market carries a result-market token, is currently
        offered, carries no line, and holds two or three live, priced
        selections naming the two participants around an optional draw.
    """
    if not isinstance(market, dict):
        return False
    if market.get(MARKET_TOKEN_FIELD) not in RESULT_MARKET_TOKENS:
        return False
    if market.get(MARKET_STATUS_FIELD) != MARKET_STATUS_OPEN:
        return False
    if market.get(MARKET_LINE_FIELD) is not None:
        return False
    return _result_selections(market, home_team, away_team) is not None


def _result_selections(
    market: dict[str, Any],
    home_team: str,
    away_team: str,
) -> list[dict[str, Any]] | None:
    """
    Read a market's selections when they form a fully priced result.

    Parameters
    ----------
    market : dict[str, Any]
        One captured market of an event.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.

    Returns
    -------
    list[dict[str, Any]] or None
        Selections in result order, or None when the market is not a fully
        priced two- or three-way result of these participants.
    """
    selections = _ordered_selections(market)
    if selections is None:
        return None
    if not _names_match(selections, home_team, away_team):
        return None
    return selections


def _ordered_selections(market: dict[str, Any]) -> list[dict[str, Any]] | None:
    """
    Read a market's selections when they are ordered and fully priced.

    Parameters
    ----------
    market : dict[str, Any]
        One captured market of an event.

    Returns
    -------
    list[dict[str, Any]] or None
        Selections in result order, or None when the market is not a fully
        priced two- or three-way result.

    Note
    ----
    A selection without a current price, or one the provider has hidden,
    suspended, or withdrawn, makes the whole market unusable rather than
    partial.
    """
    ordered = _by_result_letter(market.get(SELECTIONS_KEY) or [])
    if ordered is None:
        return None
    if any(_selection_price(selection) is None for selection in ordered):
        return None
    return ordered


def _by_result_letter(selections: list[Any]) -> list[dict[str, Any]] | None:
    """
    Order a market's selections by the result letter each one carries.

    Parameters
    ----------
    selections : list[Any]
        Selections of one market, in provider order.

    Returns
    -------
    list[dict[str, Any]] or None
        Selections in result order, or None when they are not exactly the
        selections of a two-way or three-way result.
    """
    if not MIN_RESULT_SELECTIONS <= len(selections) <= MAX_RESULT_SELECTIONS:
        return None
    if not all(isinstance(selection, dict) for selection in selections):
        return None
    letters = [selection.get(SELECTION_RESULT_FIELD) for selection in selections]
    if len(set(letters)) != len(letters) or frozenset(letters) not in RESULT_LETTER_SETS:
        return None
    return sorted(selections, key=_result_rank)


def _result_rank(selection: dict[str, Any]) -> int:
    """
    Read the position a selection takes in a result market.

    Parameters
    ----------
    selection : dict[str, Any]
        One captured selection.

    Returns
    -------
    int
        Index of the selection's result letter in the result order, or a large
        sentinel when the letter is absent, so undocumented selections sort
        last.
    """
    letter = selection.get(SELECTION_RESULT_FIELD)
    return RESULT_ORDER.index(letter) if letter in RESULT_ORDER else 99


def _names_match(
    selections: list[dict[str, Any]],
    home_team: str,
    away_team: str,
) -> bool:
    """
    Report whether a result market names its event's participants.

    Parameters
    ----------
    selections : list[dict[str, Any]]
        Selections of a market, in result order.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.

    Returns
    -------
    bool
        True when the first selection names the home participant, the last
        names the away participant, and a three-way market carries a draw in
        the middle.

    Note
    ----
    The provider abbreviates a participant differently in the event name and in
    the selection -- ``Kerala fem.`` against ``Kerala Women`` -- so the leading
    word of each name is compared rather than the whole name.
    """
    names = [_clean_text(selection.get(SELECTION_NAME_FIELD)) for selection in selections]
    if _leading_word(names[0]) != _leading_word(home_team):
        return False
    if _leading_word(names[-1]) != _leading_word(away_team):
        return False
    if len(names) == MAX_RESULT_SELECTIONS:
        return names[1].lower() in DRAW_LABELS
    return True


def _leading_word(value: str) -> str:
    """
    Read the leading word of a participant name.

    Parameters
    ----------
    value : str
        Participant name to read.

    Returns
    -------
    str
        Lowercase leading word, or an empty string when the name is blank.
    """
    words = value.lower().split()
    return words[0] if words else ""


def _selection_price(selection: Any) -> Decimal | None:
    """
    Read the current decimal price of one selection.

    Parameters
    ----------
    selection : Any
        One captured selection.

    Returns
    -------
    Decimal or None
        The current decimal price, or None when the selection is not live or
        its fractional price is absent or not a usable decimal above one.
    """
    if not isinstance(selection, dict) or not _selection_is_live(selection):
        return None
    return _fractional_price(selection)


def _selection_is_live(selection: dict[str, Any]) -> bool:
    """
    Report whether one selection is currently offered.

    Parameters
    ----------
    selection : dict[str, Any]
        One captured selection.

    Returns
    -------
    bool
        True when the selection is active, displayed, and open.
    """
    return (
        selection.get(SELECTION_ACTIVE_FIELD) is True
        and selection.get(SELECTION_DISPLAYED_FIELD) is True
        and selection.get(SELECTION_STATUS_FIELD) == MARKET_STATUS_OPEN
    )


def _fractional_price(selection: dict[str, Any]) -> Decimal | None:
    """
    Convert one selection's fractional price to decimal odds.

    Parameters
    ----------
    selection : dict[str, Any]
        One captured selection.

    Returns
    -------
    Decimal or None
        Decimal odds, or None when the fraction is absent, degenerate, or does
        not produce a usable decimal above one.
    """
    numerator = _decimal(selection.get(SELECTION_PRICE_NUM_FIELD))
    denominator = _decimal(selection.get(SELECTION_PRICE_DEN_FIELD))
    if numerator is None or denominator is None or denominator == 0:
        return None
    price = numerator / denominator + 1
    return price if price.is_finite() and price > 1 else None


def _decimal(value: Any) -> Decimal | None:
    """
    Read a provider number as a finite decimal.

    Parameters
    ----------
    value : Any
        Value to read.

    Returns
    -------
    Decimal or None
        The finite decimal, or None when the value is not a usable number.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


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
        One quote per selection, in result order.
    """
    selections = _result_selections(market, context.home_team, context.away_team) or []
    labels = _result_labels(len(selections), context)
    market_name = _market_name(len(selections))
    return [
        Quote(
            provider=PROVIDER,
            sport=context.sport,
            competition=context.competition,
            event_name=context.event_name,
            home_team=context.home_team,
            away_team=context.away_team,
            event_date_label=context.date_label,
            event_time_local=context.time_label,
            market=market_name,
            selection=selection_id,
            selection_name=selection_name,
            odds_decimal=_selection_price(selection),
            in_play=False,
            source_url=context.source_url,
            captured_at=context.captured_at,
            raw_file=context.raw_file,
        )
        for (selection_id, selection_name), selection in zip(
            labels, selections, strict=True
        )
    ]


def _result_labels(
    selection_count: int,
    context: _EventContext,
) -> tuple[tuple[str, str], ...]:
    """
    Return the selection identifiers a result market emits.

    Parameters
    ----------
    selection_count : int
        Number of priced selections in the market.
    context : _EventContext
        Metadata common to every quote of the event.

    Returns
    -------
    tuple[tuple[str, str], ...]
        Ordered pairs of selection identifier and display name, where the draw
        is displayed as the conventional ``X``.
    """
    if selection_count == MAX_RESULT_SELECTIONS:
        return (
            ("home", context.home_team),
            ("draw", DRAW_SELECTION_NAME),
            ("away", context.away_team),
        )
    return (("home", context.home_team), ("away", context.away_team))


def _market_name(selection_count: int) -> str:
    """
    Return the normalized market identifier for a result market.

    Parameters
    ----------
    selection_count : int
        Number of priced selections in the market.

    Returns
    -------
    str
        The two-way or three-way market identifier.
    """
    return MARKET_1X2 if selection_count == MAX_RESULT_SELECTIONS else MARKET_MONEYLINE


def _event_local_time(event: dict[str, Any]) -> datetime | None:
    """
    Convert an event's UTC kickoff to the provider's local timezone.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event.

    Returns
    -------
    datetime or None
        The kickoff in the provider's own market timezone, or None when the
        timestamp is missing or unreadable.
    """
    raw = event.get(EVENT_START_FIELD)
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


def _date_label(moment: datetime | None) -> str | None:
    """
    Render a local kickoff as a short date label.

    Parameters
    ----------
    moment : datetime or None
        Local kickoff, or None when the event has none.

    Returns
    -------
    str or None
        Label such as ``Jue 24 dic``, or None when no kickoff is available.
    """
    if moment is None:
        return None
    label = f"{WEEKDAY_LABELS[moment.weekday()]} {moment.day} {MONTH_LABELS[moment.month - 1]}"
    return label.capitalize()


def _time_label(moment: datetime | None) -> str | None:
    """
    Render a local kickoff as a short time label.

    Parameters
    ----------
    moment : datetime or None
        Local kickoff, or None when the event has none.

    Returns
    -------
    str or None
        Label such as ``11:00``, or None when no kickoff is available.
    """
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
    WilliamhillError
        If the parser rejects the capture.
    """
    try:
        quotes = parser(
            payload,
            source_url=source_url,
            captured_at=captured_at,
            raw_file=raw_file,
        )
    except WilliamhillParseError as exc:
        suffix = f" {error_hint}" if error_hint else ""
        raise WilliamhillError(f"{exc}{suffix}") from exc
    quotes_path = append_quotes(data_dir, quotes, captured_at, output_format)
    return quotes, quotes_path
