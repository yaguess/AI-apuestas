"""Parse TonyBet pre-match event payloads into normalized result-market quotes.

TonyBet publishes its sportsbook through a private JSON platform, so a capture
holds the provider's own documents rather than rendered markup. Each captured
document covers one sport coupon and records the alias of the coupon it came
from, the event rows, and the objects those rows reference:

* ``items`` lists the events, each naming its participants by id.
* ``relations.competitors`` names the two participants of an event, home first
  through ``competitor1Id``.
* ``relations.league`` names the competition of an event.
* ``relations.odds`` holds, per event id, every market the provider prices.

The provider also declares which market is the full-match result of each sport:
its sport configuration lists, per sport and period, the markets a coupon is
built around, and the result is the first one carrying neither a handicap nor a
total that prices two or three outcomes. A sport the provider configures no
full-match entry for uses the configuration's base entry, which is the result
market such a sport prices. A sport can declare both a three-way and a two-way
result; the second one is read only when the provider leads another sport with
that same market, because a later two-outcome entry can also be another bet,
such as draw no bet. That declaration is what this module follows, so a
result market is recognised by structure: the priced market must carry the
declared id and exactly the declared outcomes, all active and priced. Nothing is
read from the names of a priced market, which also keeps the parse free of the
English labels the platform returns for some requests.

Spread, total, and double-chance markets are rejected by the same rule, and a
market is skipped entirely when one of its outcomes is suspended, missing, or
withdrawn, because a partially priced market cannot be compared.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, NamedTuple
from zoneinfo import ZoneInfo

from ...common_functions.constants import (
    MARKET_1X2,
    MARKET_MONEYLINE,
)
from ...common_functions.models import Quote
from ...common_functions.sports import is_sport_of_interest
from .errors import TonybetError, TonybetParseError
from .storage import PROVIDER, append_quotes

# What: Timezone the provider's kickoff labels are expressed in.
# Business rule: TonyBet timestamps events in UTC while quoting Spanish local
# times, so event times must be rendered in the provider's own market timezone.
# Format: IANA timezone name.
KICKOFF_TIMEZONE = "Europe/Madrid"

# What: Timestamp format of an event kickoff in the provider payload.
# Business rule: The payload states kickoffs as UTC without an offset, which has
# to be read with this pattern before it can be converted to market local time.
# Format: strptime pattern.
EVENT_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

# What: Date label shown for a kickoff, in the provider's own format.
# Business rule: The coupon shows Spanish market dates as day-first dotted
# numbers, so the normalized label stays comparable with the site.
# Format: strftime pattern.
DATE_LABEL_FORMAT = "%d.%m.%Y"

# What: Time label shown for a kickoff, in the provider's own format.
# Business rule: The coupon shows Spanish market times on a 24-hour clock.
# Format: strftime pattern.
TIME_LABEL_FORMAT = "%H:%M"

# What: Period key the sport configuration uses for the full match.
# Business rule: The same sports are configured once per period, and only the
# full-match entry holds the result market a coupon prices.
# Format: String period key of the configuration object.
FULL_MATCH_PERIOD_KEY = "0"

# What: Configuration key holding the default markets of a sport.
# Business rule: A sport the provider configures no full-match entry for still
# prices its base market, which is therefore the result market of such a sport.
# Format: Lowercase object key of the configuration's market object.
BASE_MARKETS_KEY = "base"

# What: Status of a market that is open for betting.
# Business rule: A suspended market can still list outcomes but prices nothing,
# so only open markets are read.
# Format: Integer provider market status.
MARKET_STATUS_OPEN = 1

# What: Activity flag of an outcome that is on offer.
# Business rule: A suspended outcome of an otherwise open market makes the
# whole market unusable.
# Format: Integer provider activity flag.
OUTCOME_ACTIVE = 1

# What: Specifier values that mean a market carries no line.
# Business rule: Handicap and total markets are identified by a specifier such
# as ``hcp=1:0``; a result market carries none.
# Format: Tuple of absent specifier representations.
NO_LINE_SPECIFIERS = (None, "")

# What: Inclusive bounds on the outcome count of a modelled result market.
# Business rule: Only a two-way or three-way result fits the schema, so a
# declared market outside these bounds is not a result market.
# Format: Positive integers.
MIN_RESULT_OUTCOMES = 2
MAX_RESULT_OUTCOMES = 3

# What: Declared labels of the middle outcome of a three-way result.
# Business rule: A three-way result prices home, draw, and away in that order,
# and the provider's own configuration marks the draw with one of these labels;
# a three-way market whose middle outcome is labelled otherwise is not a result
# market and is skipped rather than guessed at.
# Format: Frozenset of uppercase provider outcome labels.
DRAW_OUTCOME_LABELS = frozenset({"X", "TIE"})

# What: Declared labels showing that a two-way market does not price its two
# participants.
# Business rule: Yes/no, over/under, odd/even, and combined-outcome markets can
# also price two outcomes without a line, but none of them is a match result.
# Format: Frozenset of uppercase outcome labels, in English and Spanish.
NON_PARTICIPANT_LABELS = DRAW_OUTCOME_LABELS | {
    "YES", "NO", "SÍ", "SI",
    "OVER", "UNDER", "MÁS", "MENOS",
    "ODD", "EVEN", "IMPAR", "PAR",
    "1X", "12", "X2",
}

# What: Selection name recorded for a draw.
# Business rule: The normalized draw is always displayed as ``X``, the same way
# the provider displays it.
# Format: Single uppercase letter.
DRAW_SELECTION_NAME = "X"

# What: TonyBet sport alias to normalized sport identifier.
# Business rule: The provider exposes its own sport routes, which must map to
# the stable identifiers shared by every provider so quotes stay comparable.
# Format: Dict of lowercase provider alias to lowercase sport slug.
SPORT_BY_ALIAS = {
    "american-football": "american_football",
    "aussie-rules": "australian_football",
    "badminton": "badminton",
    "bandy": "bandy",
    "baseball": "baseball",
    "basketball": "basketball",
    "beach-volleyball": "beach_volleyball",
    "billiards": "billiards",
    "boxing": "boxing",
    "cricket": "cricket",
    "cycling": "cycling",
    "darts": "darts",
    "dota": "esports",
    "floorball": "floorball",
    "football": "football",
    "futsal": "futsal",
    "golf": "golf",
    "handball": "handball",
    "ice-hockey": "ice_hockey",
    "mma": "mma",
    "rugby": "rugby_union",
    "rugby-league": "rugby_league",
    "snooker": "snooker",
    "squash": "squash",
    "table-tennis": "table_tennis",
    "tennis": "tennis",
    "volleyball": "volleyball",
    "water-polo": "water_polo",
}

# What: Key of a capture holding the sport documents the app requested.
# Business rule: Each document is filed under the provider sport alias of the
# coupon it was captured from.
# Format: Lowercase object key, holding a list of documents.
SPORTS_SECTION = "sports"

# What: Field and key holding a provider sport alias.
# Business rule: A captured document records the coupon alias it came from, and
# that alias is what maps it to a normalized sport.
# Format: Lowercase object key.
ALIAS_FIELD = "alias"

# What: Key holding the events of a captured sport document.
# Business rule: Each event documents exactly one fixture, and the provider
# sport id they share selects the result market the sport declares.
# Format: Lowercase object key.
ITEMS_KEY = "items"

# What: Key holding the objects a captured sport document references.
# Business rule: Participant, competition, and odds data live here, keyed by the
# event they belong to.
# Format: Lowercase object key.
RELATIONS_KEY = "relations"

# What: Event field naming the provider sport an event belongs to.
# Business rule: The captured document does not state its sport directly, so the
# sport the events share is what identifies it.
# Format: Lowercase camel-case object key.
SPORT_ID_FIELD = "sportId"

# What: Nested key holding the declared sport configuration of a capture.
# Business rule: The capture stores the provider's own configuration document,
# from which the full-match result market of each sport is read.
# Format: Lowercase camel-case object key.
SPORT_CONFIG_SECTION = "sportConfig"

# What: Key holding the declared markets of one period in the sport
# configuration.
# Business rule: The configuration nests markets by period and then by sport,
# and the result market is read from the full-match period.
# Format: Lowercase object key.
MARKETS_KEY = "markets"

# What: Relation holding the participants an event row references.
# Business rule: Event rows name their participants by id only, so the names
# and their home-first order come from this relation.
# Format: Lowercase object key.
COMPETITORS_RELATION = "competitors"

# What: Relation holding the competition an event row references.
# Business rule: Event rows name their competition by id only, so the
# competition name comes from this relation.
# Format: Lowercase object key.
LEAGUE_RELATION = "league"

# What: Relation holding the markets priced for each event.
# Business rule: Odds are not part of an event row; they arrive under this
# relation, keyed by event id.
# Format: Lowercase object key.
ODDS_RELATION = "odds"

# What: Event fields naming the home and away participant.
# Business rule: The provider always states the home participant first, and the
# result market is ordered home, draw, away from that same order.
# Format: Two lowercase camel-case object keys.
COMPETITOR_ONE_FIELD = "competitor1Id"
COMPETITOR_TWO_FIELD = "competitor2Id"

Parser = Callable[..., list[Quote]]


class _ResultMarket(NamedTuple):
    """
    Result market one sport declares for the full match.

    Parameters
    ----------
    market_id : int
        Market identifier the priced result market must carry.
    outcome_ids : tuple[int, ...]
        Outcome identifiers the priced market must carry, in result order:
        home, then the draw of a three-way result, then away.
    companion : _ResultMarket or None
        Result market of the other kind, two-way or three-way, that the sport
        declares next to this one.
    """

    market_id: int
    outcome_ids: tuple[int, ...]
    companion: _ResultMarket | None = None


class _ResultMarkets(NamedTuple):
    """
    Result markets one capture declares through its sport configuration.

    Parameters
    ----------
    by_sport : dict[str, _ResultMarket]
        Full-match result market by provider sport id.
    default : _ResultMarket or None
        Result market applied to a sport the configuration declares none for,
        read from the configuration's base entry.
    """

    by_sport: dict[str, _ResultMarket]
    default: _ResultMarket | None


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


class _SportContext(NamedTuple):
    """
    Everything one sport coupon needs to describe its own events.

    Parameters
    ----------
    alias : str
        Provider sport alias the coupon was captured from.
    result : _ResultMarket
        Result market the sport declares for the full match.
    competitors : dict[int, str]
        Participant names by competitor id.
    leagues : dict[int, str]
        Competition names by league id.
    capture : _CaptureContext
        Provenance of the capture.
    """

    alias: str
    result: _ResultMarket
    competitors: dict[int, str]
    leagues: dict[int, str]
    capture: _CaptureContext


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


def resolve_sport(alias: str) -> str:
    """
    Map a TonyBet sport alias to a stable sport identifier.

    Parameters
    ----------
    alias : str
        Provider sport alias taken from a coupon route.

    Returns
    -------
    str
        Stable sport identifier, or a slug derived from the alias.

    Note
    ----
    An alias this module does not know becomes a slug rather than a bare
    ``unknown``, so a new sport stays distinguishable instead of hiding among
    the rest.
    """
    slug = _clean_text(alias).lower()
    if slug in SPORT_BY_ALIAS:
        return SPORT_BY_ALIAS[slug]
    return _slugify(slug)


def parse_captured_events(
    payload: str,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str = "",
) -> list[Quote]:
    """
    Extract result-market quotes from a captured TonyBet payload.

    Parameters
    ----------
    payload : str
        JSON text of the captured sport documents and sport configuration.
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
    TonybetParseError
        If no result market can be extracted, or the payload holds an event
        that cannot be read.
    """
    document = _load_document(payload)
    capture = _CaptureContext(
        source_url=source_url,
        captured_at=captured_at,
        raw_file=raw_file,
    )
    result_markets = _result_markets(document.get(SPORT_CONFIG_SECTION))
    quotes, errors = _collect_quotes(
        document.get(SPORTS_SECTION) or [],
        result_markets,
        capture,
    )
    if not quotes:
        detail = f" First error: {errors[0]}" if errors else ""
        raise TonybetParseError(
            "No result-market quotes found. The provider may have changed its "
            f"payload shape or be offering no supported markets.{detail}"
        )
    if errors:
        raise TonybetParseError(
            f"Refusing partial extraction: {len(errors)} unusable sport(s). "
            + " | ".join(errors[:3])
        )
    return _deduplicate(quotes)


def _load_document(payload: str) -> dict[str, Any]:
    """
    Read the captured payload into the document it holds.

    Parameters
    ----------
    payload : str
        JSON text of the capture.

    Returns
    -------
    dict[str, Any]
        Capture document holding the captured sports and sport configuration.

    Raises
    ------
    TonybetParseError
        If the payload is not JSON, is not an object, or does not hold a
        ``sports`` mapping.
    """
    try:
        document = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise TonybetParseError(f"Capture is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise TonybetParseError("Capture must be a JSON object")
    if not isinstance(document.get(SPORTS_SECTION), list):
        raise TonybetParseError(f"Capture must hold a '{SPORTS_SECTION}' list")
    return document


def _collect_quotes(
    sports: list[Any],
    result_markets: _ResultMarkets,
    capture: _CaptureContext,
) -> tuple[list[Quote], list[str]]:
    """
    Build the quotes of every sport document of a capture.

    Parameters
    ----------
    sports : list[Any]
        Captured sport documents, in capture order.
    result_markets : _ResultMarkets
        Declared full-match result market by provider sport id.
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
    extraction is never mistaken for a complete one. A sport the project is not
    interested in is left out without being reported.
    """
    quotes: list[Quote] = []
    errors: list[str] = []
    for bucket in sports:
        alias = _document_alias(bucket)
        if alias and not is_sport_of_interest(resolve_sport(alias)):
            continue
        sport_quotes, sport_errors = _sport_quotes(
            alias,
            bucket,
            result_markets,
            capture,
        )
        quotes.extend(sport_quotes)
        errors.extend(sport_errors)
    return quotes, errors


def _document_alias(bucket: Any) -> str:
    """
    Read the provider sport alias one captured document came from.

    Parameters
    ----------
    bucket : Any
        One captured sport document.

    Returns
    -------
    str
        Sport alias recorded for the document, or an empty string when it holds
        none.
    """
    if not isinstance(bucket, dict):
        return ""
    return _clean_text(bucket.get(ALIAS_FIELD))


def _sport_quotes(
    alias: str,
    bucket: Any,
    result_markets: _ResultMarkets,
    capture: _CaptureContext,
) -> tuple[list[Quote], list[str]]:
    """
    Build the quotes of every event captured for one sport.

    Parameters
    ----------
    alias : str
        Provider sport alias the coupon was captured from.
    bucket : Any
        Captured document of that sport.
    result_markets : _ResultMarkets
        Declared full-match result market by provider sport id.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    tuple[list[Quote], list[str]]
        Quotes in capture order, and a description of the sport when it cannot
        be read.
    """
    context = _sport_context(alias, bucket, result_markets, capture)
    if context is None:
        return [], [f"[{alias}] No declared full-match result market"]
    quotes, errors = _read_events(bucket, context)
    return quotes, [f"[{alias}] {error}" for error in errors]


def _sport_context(
    alias: str,
    bucket: Any,
    result_markets: _ResultMarkets,
    capture: _CaptureContext,
) -> _SportContext | None:
    """
    Assemble the metadata one sport coupon needs to describe its events.

    Parameters
    ----------
    alias : str
        Provider sport alias the coupon was captured from.
    bucket : Any
        Captured document of that sport.
    result_markets : _ResultMarkets
        Declared full-match result market by provider sport id.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    _SportContext or None
        Sport metadata, or None when the document does not name a sport whose
        result market the provider declares.
    """
    if not isinstance(bucket, dict):
        return None
    sport_id = _sport_id(bucket)
    if sport_id is None:
        return None
    result = result_markets.by_sport.get(str(sport_id), result_markets.default)
    if result is None:
        return None
    return _SportContext(
        alias=alias,
        result=result,
        competitors=_names(bucket, COMPETITORS_RELATION),
        leagues=_names(bucket, LEAGUE_RELATION),
        capture=capture,
    )


def _sport_id(bucket: dict[str, Any]) -> int | None:
    """
    Read the provider sport id of one captured document.

    Parameters
    ----------
    bucket : dict[str, Any]
        Captured document of one sport.

    Returns
    -------
    int or None
        The sport id the document's events share, or None when it holds no
        event naming one.

    Note
    ----
    The document does not state its sport, so the id its events predominantly
    carry is what identifies it.
    """
    counts = Counter(
        item.get(SPORT_ID_FIELD)
        for item in bucket.get(ITEMS_KEY) or []
        if isinstance(item, dict) and isinstance(item.get(SPORT_ID_FIELD), int)
    )
    if not counts:
        return None
    return counts.most_common(1)[0][0]


def _read_events(
    bucket: dict[str, Any],
    context: _SportContext,
) -> tuple[list[Quote], list[str]]:
    """
    Read the quotes of every event one sport document holds.

    Parameters
    ----------
    bucket : dict[str, Any]
        Captured document of one sport.
    context : _SportContext
        Metadata of that sport.

    Returns
    -------
    tuple[list[Quote], list[str]]
        Quotes in capture order, and a description of each event that could not
        be read.
    """
    odds = _odds_by_event(bucket)
    quotes: list[Quote] = []
    errors: list[str] = []
    for event in bucket.get(ITEMS_KEY) or []:
        markets = _event_markets(odds, event)
        event_quotes, event_error = _read_event(event, markets, context)
        quotes.extend(event_quotes)
        if event_error:
            errors.append(event_error)
    return quotes, errors


def _read_event(
    event: Any,
    markets: list[dict[str, Any]],
    context: _SportContext,
) -> tuple[list[Quote], str | None]:
    """
    Read the quotes of one event, reporting an event that cannot be read.

    Parameters
    ----------
    event : Any
        One captured event row.
    markets : list[dict[str, Any]]
        Markets the provider prices for that event.
    context : _SportContext
        Metadata of the sport the event belongs to.

    Returns
    -------
    tuple[list[Quote], str or None]
        Quotes of the event and, when the event cannot be read, why.
    """
    try:
        return _event_quotes(event, markets, context), None
    except TonybetParseError as exc:
        return [], str(exc)


def _event_quotes(
    event: Any,
    markets: list[dict[str, Any]],
    context: _SportContext,
) -> list[Quote]:
    """
    Build the quotes of one event's full-match result markets.

    Parameters
    ----------
    event : Any
        One captured event row.
    markets : list[dict[str, Any]]
        Markets the provider prices for that event.
    context : _SportContext
        Metadata of the sport the event belongs to.

    Returns
    -------
    list[Quote]
        Quotes for the event's result markets, at most one three-way and one
        two-way, or an empty list when the event offers no fully priced result.

    Raises
    ------
    TonybetParseError
        If the event does not name exactly two participants.
    """
    metadata = _event_metadata(event, context)
    quotes: list[Quote] = []
    for definition in (context.result, context.result.companion):
        if definition is None:
            continue
        market = _priced_result(markets, definition)
        if market is not None:
            quotes.extend(_market_quotes(market, definition, metadata))
    return quotes


def _event_metadata(event: dict[str, Any], context: _SportContext) -> _EventContext:
    """
    Assemble the metadata of one event.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event row.
    context : _SportContext
        Metadata of the sport the event belongs to.

    Returns
    -------
    _EventContext
        Metadata common to every quote of the event.

    Raises
    ------
    TonybetParseError
        If the event does not name exactly two participants.
    """
    home_team, away_team = _participants(event, context.competitors)
    return _EventContext(
        sport=resolve_sport(context.alias),
        competition=_competition(event, context.leagues),
        event_name=f"{home_team} v {away_team}",
        home_team=home_team,
        away_team=away_team,
        date_label=_date_label(event),
        time_label=_time_label(event),
        source_url=context.capture.source_url,
        captured_at=context.capture.captured_at,
        raw_file=context.capture.raw_file,
    )


def _participants(event: dict[str, Any], competitors: dict[int, str]) -> tuple[str, str]:
    """
    Read the two participant names of an event.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event row.
    competitors : dict[int, str]
        Participant names by competitor id.

    Returns
    -------
    tuple[str, str]
        Home and away participant names.

    Raises
    ------
    TonybetParseError
        If the event does not name exactly two known, non-empty participants.
    """
    names = [
        competitors.get(event.get(field))
        for field in (COMPETITOR_ONE_FIELD, COMPETITOR_TWO_FIELD)
    ]
    if not all(names):
        raise TonybetParseError(
            f"Expected two named participants; got {names} for event "
            f"{event.get('id')!r}"
        )
    return names[0], names[1]


def _priced_result(
    markets: list[dict[str, Any]],
    definition: _ResultMarket,
) -> dict[str, Any] | None:
    """
    Select the declared result market of an event among its priced markets.

    Parameters
    ----------
    markets : list[dict[str, Any]]
        Markets the provider prices for one event.
    definition : _ResultMarket
        Result market the sport declares for the full match.

    Returns
    -------
    dict[str, Any] or None
        The declared market when it is fully priced, or None when the event
        offers no such market.
    """
    for market in markets:
        if _ordered_outcomes(market, definition) is not None:
            return market
    return None


def _ordered_outcomes(
    market: Any,
    definition: _ResultMarket,
) -> list[dict[str, Any]] | None:
    """
    Read a market's outcomes when it is the fully priced declared result.

    Parameters
    ----------
    market : Any
        One captured market of an event.
    definition : _ResultMarket
        Result market the sport declares for the full match.

    Returns
    -------
    list[dict[str, Any]] or None
        Outcomes in result order, or None when the market is not the declared
        result or is not completely priced.

    Note
    ----
    The market must carry exactly the declared outcomes, so a market with an
    extra outcome, a missing outcome, or a line is never read as a result.
    """
    if not isinstance(market, dict) or market.get("id") != definition.market_id:
        return None
    if market.get("status") != MARKET_STATUS_OPEN or not _is_line_free(market):
        return None
    outcomes = _outcomes_by_id(market)
    if set(outcomes) != set(definition.outcome_ids):
        return None
    ordered = [outcomes[outcome_id] for outcome_id in definition.outcome_ids]
    if any(_outcome_price(outcome) is None for outcome in ordered):
        return None
    return ordered


def _outcomes_by_id(market: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """
    Index a market's outcomes by their identifier.

    Parameters
    ----------
    market : dict[str, Any]
        One captured market of an event.

    Returns
    -------
    dict[int, dict[str, Any]]
        Outcome documents by outcome id, leaving out malformed entries.
    """
    return {
        outcome.get("id"): outcome
        for outcome in market.get("outcomes") or []
        if isinstance(outcome, dict) and isinstance(outcome.get("id"), int)
    }


def _outcome_price(outcome: dict[str, Any]) -> Decimal | None:
    """
    Read the current decimal price of one outcome.

    Parameters
    ----------
    outcome : dict[str, Any]
        One captured outcome of a market.

    Returns
    -------
    Decimal or None
        The current decimal price, or None when the outcome is suspended or its
        price is absent or not a usable decimal above one.
    """
    if outcome.get("active") != OUTCOME_ACTIVE:
        return None
    raw = outcome.get("odds")
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        return None
    price = Decimal(str(raw))
    if not price.is_finite() or price <= 1:
        return None
    return price


def _market_quotes(
    market: dict[str, Any],
    definition: _ResultMarket,
    metadata: _EventContext,
) -> list[Quote]:
    """
    Build the quotes of a three-way or two-way result market.

    Parameters
    ----------
    market : dict[str, Any]
        The selected result market.
    definition : _ResultMarket
        Result market the sport declares for the full match.
    metadata : _EventContext
        Metadata common to every quote of the event.

    Returns
    -------
    list[Quote]
        One quote per outcome, in result order.
    """
    outcomes = _ordered_outcomes(market, definition) or []
    market_name = _market_name(definition)
    selections = _result_selections(len(outcomes), metadata)
    return [
        Quote(
            provider=PROVIDER,
            sport=metadata.sport,
            competition=metadata.competition,
            event_name=metadata.event_name,
            home_team=metadata.home_team,
            away_team=metadata.away_team,
            event_date_label=metadata.date_label,
            event_time_local=metadata.time_label,
            market=market_name,
            selection=selection,
            selection_name=name,
            odds_decimal=_outcome_price(outcome),
            in_play=False,
            source_url=metadata.source_url,
            captured_at=metadata.captured_at,
            raw_file=metadata.raw_file,
        )
        for (selection, name), outcome in zip(selections, outcomes, strict=True)
    ]


def _result_selections(
    outcome_count: int,
    metadata: _EventContext,
) -> tuple[tuple[str, str], ...]:
    """
    Return the selection identifiers a result market emits.

    Parameters
    ----------
    outcome_count : int
        Number of priced outcomes in the market.
    metadata : _EventContext
        Metadata common to every quote of the event.

    Returns
    -------
    tuple[tuple[str, str], ...]
        Ordered pairs of selection identifier and display name, where the draw
        is displayed as the conventional ``X``.
    """
    if outcome_count == MAX_RESULT_OUTCOMES:
        return (
            ("home", metadata.home_team),
            ("draw", DRAW_SELECTION_NAME),
            ("away", metadata.away_team),
        )
    return (("home", metadata.home_team), ("away", metadata.away_team))


def _market_name(definition: _ResultMarket) -> str:
    """
    Return the normalized market identifier of a result market.

    Parameters
    ----------
    definition : _ResultMarket
        Result market the sport declares for the full match.

    Returns
    -------
    str
        The two-way or three-way market identifier.
    """
    if len(definition.outcome_ids) == MAX_RESULT_OUTCOMES:
        return MARKET_1X2
    return MARKET_MONEYLINE


def _is_line_free(market: dict[str, Any]) -> bool:
    """
    Report whether a market carries no line.

    Parameters
    ----------
    market : dict[str, Any]
        One captured market, either as declared by the sport configuration or
        as priced for an event.

    Returns
    -------
    bool
        True when the market is neither a handicap nor a total and carries no
        specifier.
    """
    metadata = market.get("metaData")
    flags = metadata if isinstance(metadata, dict) else {}
    if flags.get("isHandicap") or flags.get("isTotal"):
        return False
    return market.get("specifiers") in NO_LINE_SPECIFIERS


def _result_markets(sport_config: Any) -> _ResultMarkets:
    """
    Read the result markets a capture's sport configuration declares.

    Parameters
    ----------
    sport_config : Any
        Sport configuration document of the capture.

    Returns
    -------
    _ResultMarkets
        Declared result market by provider sport id, and the default result
        market the configuration applies to a sport it declares none for.

    Note
    ----
    The base entry names no period, so any of its markets that the
    configuration declares only for a part of the match is left out.
    """
    full_match = _config_section(sport_config, FULL_MATCH_PERIOD_KEY)
    leading = _leading_results(full_match)
    return _ResultMarkets(
        by_sport=_declared_by_sport(full_match, leading),
        default=_declared_result(
            _config_section(sport_config, BASE_MARKETS_KEY),
            leading,
            _partial_market_ids(sport_config),
        ),
    )


def _leading_results(periods: Any) -> frozenset[_ResultMarket]:
    """
    Collect the result markets the provider lists first for some sport.

    Parameters
    ----------
    periods : Any
        Declared full-match markets, keyed by provider sport id.

    Returns
    -------
    frozenset[_ResultMarket]
        Result markets that open the declaration of at least one sport.
    """
    entries = periods.values() if isinstance(periods, dict) else ()
    openings = [market for entry in entries for market in _entry_markets(entry)[:1]]
    definitions = (_declared_market(market) for market in openings)
    return frozenset(definition for definition in definitions if definition is not None)


def _partial_market_ids(sport_config: Any) -> frozenset[int]:
    """
    Collect the markets declared only for a part of the match.

    Parameters
    ----------
    sport_config : Any
        Sport configuration document of the capture.

    Returns
    -------
    frozenset[int]
        Identifiers declared for a numbered period other than the full match
        and never for the full match.
    """
    sections = sport_config.get(MARKETS_KEY) if isinstance(sport_config, dict) else None
    partial: set[int] = set()
    full: set[int] = set()
    for key, periods in (sections if isinstance(sections, dict) else {}).items():
        if not key.isdigit() or not isinstance(periods, dict):
            continue
        ids = full if key == FULL_MATCH_PERIOD_KEY else partial
        for entry in periods.values():
            ids.update(
                market["id"]
                for market in _entry_markets(entry)
                if isinstance(market, dict) and isinstance(market.get("id"), int)
            )
    return frozenset(partial - full)


def _entry_markets(entry: Any) -> list[Any]:
    """
    Read the markets one configuration entry lists.

    Parameters
    ----------
    entry : Any
        Market configuration of one sport.

    Returns
    -------
    list[Any]
        Declared markets in provider order, empty when the entry holds none.
    """
    markets = entry.get(MARKETS_KEY) if isinstance(entry, dict) else None
    return markets if isinstance(markets, list) else []


def _declared_by_sport(
    periods: Any,
    leading: frozenset[_ResultMarket],
) -> dict[str, _ResultMarket]:
    """
    Read the declared result market of every sport of one period.

    Parameters
    ----------
    periods : Any
        Declared markets of one period, keyed by provider sport id.
    leading : frozenset[_ResultMarket]
        Result markets the provider lists first for some sport.

    Returns
    -------
    dict[str, _ResultMarket]
        Result market by provider sport id, omitting sports whose entry
        declares no result market.
    """
    if not isinstance(periods, dict):
        return {}
    definitions: dict[str, _ResultMarket] = {}
    for sport_id, entry in periods.items():
        definition = _declared_result(entry, leading)
        if definition is not None:
            definitions[str(sport_id)] = definition
    return definitions


def _config_section(sport_config: Any, key: str) -> Any:
    """
    Read one section of the markets a sport configuration declares.

    Parameters
    ----------
    sport_config : Any
        Sport configuration document of the capture.
    key : str
        Section key to read, either a period or the base default.

    Returns
    -------
    Any
        Declared markets of that section, or None when the configuration is
        absent or does not hold the section.
    """
    if not isinstance(sport_config, dict):
        return None
    periods = sport_config.get(MARKETS_KEY)
    return periods.get(key) if isinstance(periods, dict) else None


def _declared_result(
    entry: Any,
    leading: frozenset[_ResultMarket],
    excluded_ids: frozenset[int] = frozenset(),
) -> _ResultMarket | None:
    """
    Read the result market one sport declares for the full match.

    Parameters
    ----------
    entry : Any
        Full-match market configuration of one sport.
    leading : frozenset[_ResultMarket]
        Result markets the provider lists first for some sport.
    excluded_ids : frozenset[int]
        Identifiers of markets that are not full-match results.

    Returns
    -------
    _ResultMarket or None
        The first declared market that prices two or three outcomes without a
        line, with its companion of the other kind when the sport declares one,
        or None when the sport declares no result.

    Note
    ----
    The provider lists the markets its coupons are built around with the result
    market first, so the first qualifying entry is the sport's result market.
    A later entry can price two outcomes and still be another bet, such as draw
    no bet, so a companion must also lead the declaration of some sport.
    """
    definitions = (_declared_market(market) for market in _entry_markets(entry))
    results = [
        definition
        for definition in definitions
        if definition is not None and definition.market_id not in excluded_ids
    ]
    if not results:
        return None
    first = results[0]
    for other in results[1:]:
        if len(other.outcome_ids) != len(first.outcome_ids) and other in leading:
            return first._replace(companion=other)
    return first


def _declared_market(market: Any) -> _ResultMarket | None:
    """
    Read one declared market as a result market when it qualifies.

    Parameters
    ----------
    market : Any
        One market of a sport's declared full-match markets.

    Returns
    -------
    _ResultMarket or None
        The declared result market, or None when the market is not a two- or
        three-way market without a line, when its draw is not labelled as the
        conventional draw, or when a two-way outcome is not a participant.
    """
    if not isinstance(market, dict) or not _is_line_free(market):
        return None
    if not isinstance(market.get("id"), int):
        return None
    outcomes = market.get("outcomes") or []
    if not MIN_RESULT_OUTCOMES <= len(outcomes) <= MAX_RESULT_OUTCOMES:
        return None
    outcome_ids = _declared_outcome_ids(outcomes)
    if outcome_ids is None:
        return None
    return _ResultMarket(market_id=market.get("id"), outcome_ids=outcome_ids)


def _declared_outcome_ids(outcomes: list[Any]) -> tuple[int, ...] | None:
    """
    Read the ordered outcome identifiers of a declared result market.

    Parameters
    ----------
    outcomes : list[Any]
        Declared outcomes of the market, in result order.

    Returns
    -------
    tuple[int, ...] or None
        Outcome identifiers, or None when an outcome is malformed, when the
        middle outcome of a three-way market is not the declared draw label, or
        when a two-way market labels an outcome as something other than a
        participant.
    """
    ids = tuple(
        outcome.get("id")
        for outcome in outcomes
        if isinstance(outcome, dict) and isinstance(outcome.get("id"), int)
    )
    if len(ids) != len(outcomes):
        return None
    if len(ids) == MAX_RESULT_OUTCOMES:
        return ids if _is_draw(outcomes[1]) else None
    labels = {_clean_text(outcome.get("fullName")).upper() for outcome in outcomes}
    return None if labels & NON_PARTICIPANT_LABELS else ids


def _is_draw(outcome: dict[str, Any]) -> bool:
    """
    Report whether a declared outcome is labelled as the draw.

    Parameters
    ----------
    outcome : dict[str, Any]
        Declared outcome of a three-way market.

    Returns
    -------
    bool
        True when the outcome carries one of the provider's draw labels.
    """
    return _clean_text(outcome.get("fullName")).upper() in DRAW_OUTCOME_LABELS


def _odds_by_event(bucket: dict[str, Any]) -> dict[str, Any]:
    """
    Read the priced markets of a sport document, keyed by event id.

    Parameters
    ----------
    bucket : dict[str, Any]
        Captured document of one sport.

    Returns
    -------
    dict[str, Any]
        Priced markets by event id, empty when the document holds none.
    """
    odds = _relations(bucket).get(ODDS_RELATION)
    return odds if isinstance(odds, dict) else {}


def _event_markets(odds: dict[str, Any], event: Any) -> list[dict[str, Any]]:
    """
    Read the markets priced for one event.

    Parameters
    ----------
    odds : dict[str, Any]
        Priced markets of a sport document, keyed by event id.
    event : Any
        One captured event row.

    Returns
    -------
    list[dict[str, Any]]
        Markets of the event, empty when the price payload is absent or is not
        a list.
    """
    if not isinstance(event, dict):
        return []
    markets = odds.get(str(event.get("id"))) or []
    return markets if isinstance(markets, list) else []


def _relations(bucket: dict[str, Any]) -> dict[str, Any]:
    """
    Read the referenced objects of a sport document.

    Parameters
    ----------
    bucket : dict[str, Any]
        Captured document of one sport.

    Returns
    -------
    dict[str, Any]
        Referenced objects by relation name, empty when the document holds
        none.
    """
    relations = bucket.get(RELATIONS_KEY)
    return relations if isinstance(relations, dict) else {}


def _names(bucket: dict[str, Any], relation: str) -> dict[int, str]:
    """
    Index one relation's display names by identifier.

    Parameters
    ----------
    bucket : dict[str, Any]
        Captured document of one sport.
    relation : str
        Relation name holding the objects to index.

    Returns
    -------
    dict[int, str]
        Display names by object id, leaving out entries without a name.
    """
    entries = _relations(bucket).get(relation) or []
    return {
        entry.get("id"): _clean_text(entry.get("name"))
        for entry in entries
        if isinstance(entry, dict) and entry.get("name") and isinstance(entry.get("id"), int)
    }


def _competition(event: dict[str, Any], leagues: dict[int, str]) -> str:
    """
    Read the competition name of an event.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event row.
    leagues : dict[int, str]
        Competition names by league id.

    Returns
    -------
    str
        Competition name, or an empty string when the event names no known
        competition.
    """
    return leagues.get(event.get("leagueId"), "")


def _kickoff(event: dict[str, Any]) -> datetime | None:
    """
    Convert an event's UTC kickoff to the provider's local timezone.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event row.

    Returns
    -------
    datetime or None
        The kickoff in the provider's own market timezone, or None when the
        timestamp is missing or unreadable.
    """
    raw = event.get("time")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        moment = datetime.strptime(raw, EVENT_TIME_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return moment.astimezone(ZoneInfo(KICKOFF_TIMEZONE))


def _date_label(event: dict[str, Any]) -> str | None:
    """
    Read the local kickoff date as a short label.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event row.

    Returns
    -------
    str or None
        Label such as ``24.12.2026``, or None when no kickoff is available.
    """
    moment = _kickoff(event)
    return moment.strftime(DATE_LABEL_FORMAT) if moment else None


def _time_label(event: dict[str, Any]) -> str | None:
    """
    Read the local kickoff time as a short label.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event row.

    Returns
    -------
    str or None
        Label such as ``03:00``, or None when no kickoff is available.
    """
    moment = _kickoff(event)
    return moment.strftime(TIME_LABEL_FORMAT) if moment else None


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
        Lowercase identifier with every other character replaced by an
        underscore, or ``unknown`` when nothing is left.
    """
    slug = "".join(character if character.isalnum() else "_" for character in value.lower())
    return slug.strip("_") or "unknown"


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
    TonybetError
        If the parser rejects the capture.
    """
    try:
        quotes = parser(
            payload,
            source_url=source_url,
            captured_at=captured_at,
            raw_file=raw_file,
        )
    except TonybetParseError as exc:
        suffix = f" {error_hint}" if error_hint else ""
        raise TonybetError(f"{exc}{suffix}") from exc
    quotes_path = append_quotes(data_dir, quotes, captured_at, output_format)
    return quotes, quotes_path
