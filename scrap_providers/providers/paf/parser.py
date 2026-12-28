"""Parse PAF pre-match event payloads into normalized result-market quotes.

PAF publishes its sportsbook through the Kambi offering API, so a capture holds
the provider's own event documents rather than rendered markup. One document
carries a sport's whole listing, and every entry of that listing pairs an event
with the markets the provider currently prices for it:

* ``event.homeName`` and ``event.awayName`` name the two participants.
* ``event.path`` is the sport, region, and competition breadcrumb.
* ``betOffers`` lists the priced markets, each with its own ordered outcomes.

A result market is recognised from the offer type and from the outcome types
rather than from a market name, because the name is translated and changes per
sport: the offer must be a match offer, and its outcomes must be one home and
one away outcome, plus a draw outcome when the provider quotes three prices.
The offer's criterion must then cover the full match, because a half, a set, or
a draw-no-bet offer shares both the offer type and the outcome types.

Spread and total markets are skipped as well, because they carry a line value
the schema does not model. In-play events and sports outside the project's scope
are skipped too. An event that prices both a three-way and a two-way result
yields both markets.
"""

from __future__ import annotations

import json
import re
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
from .errors import PafError, PafParseError
from .storage import PROVIDER, append_quotes

# What: Timezone the provider's kickoff labels are expressed in.
# Business rule: PAF publishes UTC timestamps while quoting Spanish local
# times, so event times must be rendered in the provider's own market timezone.
# Format: IANA timezone name.
EVENT_TIMEZONE = "Europe/Madrid"

# What: Offer type of the provider's match-result market.
# Business rule: The provider publishes several match offers per event, so the
# result market is selected by this type rather than by its translated name.
# Format: Integer Kambi bet-offer type identifier.
RESULT_OFFER_TYPE_ID = 2

# What: Prefix of the criterion lifetimes that cover the full match.
# Business rule: The provider publishes ``FULL_TIME`` and ``FULL_TIME_OVERTIME``
# for a whole match and another value for a part of it. Sports such as tennis
# publish no lifetime, so only a different value rejects an offer.
# Format: Uppercase Kambi criterion lifetime prefix.
FULL_MATCH_LIFETIME_PREFIX = "FULL_TIME"

# What: Criterion names of match offers that are not the full-match result.
# Business rule: Parts of a match, draw-no-bet, qualification, and series offers
# share the offer type and outcome types of the result, and not every sport
# publishes a lifetime. Both the English and the Spanish names are read.
# Format: Case-insensitive regular expression searched in a criterion name.
NON_RESULT_CRITERION_PATTERN = re.compile(
    r"\b(?:half|quarter|period|sets?|maps?|frames?|legs?|rounds?|games? \d+"
    r"|\d+(?:st|nd|rd|th)|first|second|third|fourth"
    r"|draw no bet|double chance|handicap|to qualify|to advance|series"
    r"|mitad|parte|cuarto|per[ií]odo|mapas?|asaltos?|primer[ao]?|segund[ao]"
    r"|empate no|doble oportunidad|h[aá]ndicap|clasifica\w*|serie)\b",
    re.IGNORECASE,
)

# What: Minimum and maximum outcome counts of a modelled market.
# Business rule: Only a two-way or three-way result fits the schema.
# Format: Inclusive integer bounds on the outcome count.
MIN_OUTCOMES = 2
MAX_OUTCOMES = 3

# What: Outcome type naming the home side of a match offer.
# Business rule: Outcome order is not guaranteed, so the sides are ordered by
# the provider's own outcome type rather than by their position in the payload.
# Format: Uppercase Kambi outcome type identifier.
HOME_OUTCOME_TYPE = "OT_ONE"

# What: Outcome type naming the draw of a match offer.
# Business rule: A three-way result is recognised by this outcome type, which
# is never used by a two-way market.
# Format: Uppercase Kambi outcome type identifier.
DRAW_OUTCOME_TYPE = "OT_CROSS"

# What: Outcome type naming the away side of a match offer.
# Business rule: Outcome order is not guaranteed, so the sides are ordered by
# the provider's own outcome type rather than by their position in the payload.
# Format: Uppercase Kambi outcome type identifier.
AWAY_OUTCOME_TYPE = "OT_TWO"

# What: Outcome status the provider publishes for a price it will accept.
# Business rule: An outcome that is suspended or closed makes its whole market
# unusable rather than partial, so only this status is priced.
# Format: Uppercase Kambi outcome status identifier.
OPEN_OUTCOME_STATUS = "OPEN"

# What: Event state naming a match that has not kicked off.
# Business rule: The listing mixes pre-match and in-play events, and the schema
# records pre-match prices only.
# Format: Uppercase Kambi event state identifier.
PRE_MATCH_STATE = "NOT_STARTED"

# What: Divisor turning the provider's published odds into decimal odds.
# Business rule: The offering API publishes odds in thousandths, so 2080 is the
# decimal price 2.08.
# Format: Decimal divisor applied to the raw integer odds.
ODDS_SCALE = Decimal(1000)

# What: Outcome labels that mean "draw" in the provider's result markets.
# Business rule: A three-way result is only accepted when its middle outcome
# carries one of these labels, so a first-goal market that repeats the two
# participants around another label cannot pass as a result.
# Format: Frozenset of lowercase labels.
DRAW_LABELS = frozenset({"x", "empate", "draw", "tie"})

# What: Outcome labels that mean "home" without naming the participant.
# Business rule: The provider sometimes labels a moneyline outcome by its
# position instead of by the team name, and both spellings are the same result.
# Format: Frozenset of lowercase labels.
HOME_LABELS = frozenset({"1", "local", "casa", "home"})

# What: Outcome labels that mean "away" without naming the participant.
# Business rule: The provider sometimes labels a moneyline outcome by its
# position instead of by the team name, and both spellings are the same result.
# Format: Frozenset of lowercase labels.
AWAY_LABELS = frozenset({"2", "visitante", "fuera", "away"})

# What: Provider breadcrumb key to normalized sport identifier.
# Business rule: The breadcrumb is the provider's own sport taxonomy, and it is
# the only reliable source of the sport because the offering API also reports
# codes that name a game rather than a sport.
# Format: Dict of lowercase breadcrumb key to lowercase sport slug.
SPORT_BY_PATH_KEY = {
    "football": "football",
    "tennis": "tennis",
    "basketball": "basketball",
    "american_football": "american_football",
    "australian_rules": "australian_football",
    "ice_hockey": "ice_hockey",
    "table_tennis": "table_tennis",
    "handball": "handball",
    "volleyball": "volleyball",
    "baseball": "baseball",
    "cricket": "cricket",
    "darts": "darts",
    "snooker": "snooker",
    "boxing": "boxing",
    "ufc_mma": "mma",
    "wrestling": "wrestling",
    "wwe_pro_wrestling": "wrestling",
    "esports": "esports",
    "esports_football": "esports_football",
    "esports_basketball": "esports",
    "bandy": "bandy",
    "floorball": "floorball",
    "lacrosse": "lacrosse",
    "rugby_league": "rugby_league",
    "rugby_union": "rugby_union",
    "formula_1": "formula_1",
    "motorsports": "motorsports",
    "golf": "golf",
    "cycling": "cycling",
    "sailing": "sailing",
    "gaelic_sports": "gaelic_games",
    "winter_sports": "winter_sports",
    "olympic_games": "olympic_games",
    "chess": "chess",
    "bowling": "bowling",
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
# Business rule: The provider splits sport, region, and competition into path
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


def resolve_sport(sport_code: str, path_keys: list[str]) -> str:
    """
    Map a PAF breadcrumb key to a stable sport identifier.

    Parameters
    ----------
    sport_code : str
        Provider sport code, such as ``COUNTER_STRIKE``.
    path_keys : list[str]
        Breadcrumb term keys of the event, from sport down to competition.

    Returns
    -------
    str
        Stable sport identifier, or a slug derived from the input.

    Note
    ----
    The breadcrumb wins over the code because PAF's codes go down to the game
    level, so one code names a title such as ``DOTA`` rather than a sport.
    Unknown keys become a slug rather than a bare ``unknown``, so a new sport
    stays distinguishable instead of hiding among the rest.
    """
    key = _clean_text(path_keys[0]).lower() if path_keys else ""
    if key in SPORT_BY_PATH_KEY:
        return SPORT_BY_PATH_KEY[key]
    return _slugify(key or _clean_text(sport_code).lower())


def parse_captured_events(
    payload: str,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str = "",
) -> list[Quote]:
    """
    Extract result-market quotes from a captured PAF payload.

    Parameters
    ----------
    payload : str
        JSON text of the captured event documents, keyed by sport hub.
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
    PafParseError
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
        raise PafParseError(
            "No result-market quotes found. The provider may have changed its "
            f"payload shape or be offering no supported markets.{detail}"
        )
    if errors:
        raise PafParseError(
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
        Event documents keyed by the sport hub they were captured for.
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
    for hub, events in document.items():
        hub_quotes, hub_errors = _hub_quotes(hub, events, capture)
        quotes.extend(hub_quotes)
        errors.extend(hub_errors)
    return quotes, errors


def _hub_quotes(
    hub: str,
    events: list[dict[str, Any]],
    capture: _CaptureContext,
) -> tuple[list[Quote], list[str]]:
    """
    Build the quotes of every event captured for one sport hub.

    Parameters
    ----------
    hub : str
        Sport hub the events were captured for.
    events : list[dict[str, Any]]
        Event documents of that hub.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    tuple[list[Quote], list[str]]
        Quotes in capture order, and a description of each event that could not
        be read, labelled with its hub.
    """
    quotes: list[Quote] = []
    errors: list[str] = []
    for event in events:
        try:
            quotes.extend(_event_quotes(event, capture))
        except PafParseError as exc:
            errors.append(f"[{hub}] {exc}")
    return quotes, errors


def _load_document(payload: str) -> dict[str, list[dict[str, Any]]]:
    """
    Read the captured payload into a hub slug to event list mapping.

    Parameters
    ----------
    payload : str
        JSON text of the captured event documents.

    Returns
    -------
    dict[str, list[dict[str, Any]]]
        Event documents keyed by the sport hub they were captured for.

    Raises
    ------
    PafParseError
        If the payload is not JSON or does not hold a ``sports`` mapping.
    """
    try:
        document = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise PafParseError(f"Capture is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise PafParseError("Capture must be a JSON object")
    sports = document.get("sports")
    if not isinstance(sports, dict):
        raise PafParseError("Capture must hold a 'sports' mapping")
    return sports


def _event_quotes(
    event: dict[str, Any],
    capture: _CaptureContext,
) -> list[Quote]:
    """
    Build the quotes of one event's result markets.

    Parameters
    ----------
    event : dict[str, Any]
        One captured listing entry, holding an event and its markets.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    list[Quote]
        Quotes for the event's result markets, or an empty list when the event
        is already in play, belongs to a sport out of scope, or offers no fully
        priced result.

    Raises
    ------
    PafParseError
        If the entry does not hold an event naming exactly two participants.
    """
    details = _event_details(event)
    if _clean_text(details.get("state")).upper() != PRE_MATCH_STATE:
        return []
    if not is_sport_of_interest(_event_sport(details)):
        return []
    home_team, away_team = _participants(details)
    context = _event_context(details, home_team, away_team, capture)
    return [
        quote
        for outcomes in _result_markets(event, home_team, away_team)
        for quote in _market_quotes(outcomes, context)
    ]


def _event_sport(details: dict[str, Any]) -> str:
    """
    Read the normalized sport of an event.

    Parameters
    ----------
    details : dict[str, Any]
        The event document the entry describes.

    Returns
    -------
    str
        Stable sport identifier.
    """
    keys = _path_keys(details)
    # The platform files virtual football below real football, with its sport code.
    if "esports_football" in keys:
        return "esports_football"
    return resolve_sport(_clean_text(details.get("sport")), keys)


def _event_details(entry: dict[str, Any]) -> dict[str, Any]:
    """
    Read the event document of one captured listing entry.

    Parameters
    ----------
    entry : dict[str, Any]
        One captured listing entry.

    Returns
    -------
    dict[str, Any]
        The event document the entry describes.

    Raises
    ------
    PafParseError
        If the entry does not hold an event object.
    """
    details = entry.get("event") if isinstance(entry, dict) else None
    if not isinstance(details, dict):
        raise PafParseError(f"Listing entry holds no event object: {entry!r}")
    return details


def _event_context(
    details: dict[str, Any],
    home_team: str,
    away_team: str,
    capture: _CaptureContext,
) -> _EventContext:
    """
    Gather the metadata every quote of one event shares.

    Parameters
    ----------
    details : dict[str, Any]
        The event document the entry describes.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    _EventContext
        Metadata common to every quote of the event.
    """
    return _EventContext(
        sport=_event_sport(details),
        competition=_competition(details),
        event_name=f"{home_team} v {away_team}",
        home_team=home_team,
        away_team=away_team,
        date_label=_date_label(details),
        time_label=_time_label(details),
        source_url=capture.source_url,
        captured_at=capture.captured_at,
        raw_file=capture.raw_file,
    )


def _participants(details: dict[str, Any]) -> tuple[str, str]:
    """
    Read the two participant names of an event.

    Parameters
    ----------
    details : dict[str, Any]
        The event document the entry describes.

    Returns
    -------
    tuple[str, str]
        Home and away participant names.

    Raises
    ------
    PafParseError
        If the event does not name exactly two non-empty distinct participants.
    """
    home_team = _clean_text(details.get("homeName"))
    away_team = _clean_text(details.get("awayName"))
    if not home_team or not away_team:
        raise PafParseError(
            f"An event does not name two participants: {details.get('name')!r}"
        )
    if home_team.casefold() == away_team.casefold():
        raise PafParseError(
            f"An event names the same participant twice: {details.get('name')!r}"
        )
    return home_team, away_team


def _result_markets(
    entry: dict[str, Any],
    home_team: str,
    away_team: str,
) -> list[list[dict[str, Any]]]:
    """
    Select the fully priced result markets of one captured listing entry.

    Parameters
    ----------
    entry : dict[str, Any]
        One captured listing entry, holding an event and its markets.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.

    Returns
    -------
    list[list[dict[str, Any]]]
        Outcomes of each result market ordered home, draw, away. The list holds
        at most one three-way and one two-way market, and is empty when the
        event offers no fully priced result.

    Note
    ----
    Candidates are recognised by their offer type, their criterion, and the
    shape of their outcomes. The first candidate of each market wins.
    """
    markets: dict[str, list[dict[str, Any]]] = {}
    for offer in entry.get("betOffers") or []:
        if (offer.get("betOfferType") or {}).get("id") != RESULT_OFFER_TYPE_ID:
            continue
        if not _covers_full_match(offer):
            continue
        outcomes = _ordered_outcomes(offer.get("outcomes") or [], home_team, away_team)
        if outcomes is not None:
            markets.setdefault(_market_name(len(outcomes)), outcomes)
    return list(markets.values())


def _covers_full_match(offer: dict[str, Any]) -> bool:
    """
    Report whether a match offer prices the result of the full match.

    Parameters
    ----------
    offer : dict[str, Any]
        One captured match offer.

    Returns
    -------
    bool
        True when the criterion names no part of the match and no other bet. An
        offer without a named criterion is rejected, because its scope cannot be
        verified.
    """
    criterion = offer.get("criterion") or {}
    lifetime = _clean_text(criterion.get("lifetime")).upper()
    if lifetime and not lifetime.startswith(FULL_MATCH_LIFETIME_PREFIX):
        return False
    names = [_clean_text(criterion.get(key)) for key in ("englishLabel", "label")]
    if not any(names):
        return False
    return not any(NON_RESULT_CRITERION_PATTERN.search(name) for name in names)


def _ordered_outcomes(
    outcomes: list[dict[str, Any]],
    home_team: str,
    away_team: str,
) -> list[dict[str, Any]] | None:
    """
    Order a market's outcomes and require it to be a priced result.

    Parameters
    ----------
    outcomes : list[dict[str, Any]]
        Outcomes of one market, in provider order.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.

    Returns
    -------
    list[dict[str, Any]] or None
        Outcomes ordered home, draw, away, or None when the market is not a
        fully priced two-way or three-way result.

    Note
    ----
    A line value makes the market a spread rather than a result, and an outcome
    the provider has suspended, closed, or left unpriced makes the whole market
    unusable rather than partial.
    """
    if not _is_result_shape(outcomes):
        return None
    by_type = _outcomes_by_type(outcomes)
    order = _result_type_order(by_type)
    if order is None:
        return None
    ordered = [by_type[name] for name in order]
    if not _labels_name_the_result(ordered, home_team, away_team):
        return None
    return ordered if _is_fully_priced(ordered) else None


def _is_result_shape(outcomes: list[dict[str, Any]]) -> bool:
    """
    Report whether an outcome list can describe a result market at all.

    Parameters
    ----------
    outcomes : list[dict[str, Any]]
        Outcomes of one market, in provider order.

    Returns
    -------
    bool
        True when the list holds two or three outcomes and none of them carries
        a line, which is what a result market looks like.
    """
    if not MIN_OUTCOMES <= len(outcomes) <= MAX_OUTCOMES:
        return False
    return not any(outcome.get("line") is not None for outcome in outcomes)


def _is_fully_priced(outcomes: list[dict[str, Any]]) -> bool:
    """
    Report whether every outcome of a market carries a usable open price.

    Parameters
    ----------
    outcomes : list[dict[str, Any]]
        Outcomes of one market, in selection order.

    Returns
    -------
    bool
        True when each outcome is open and priced.
    """
    return all(_outcome_price(outcome) is not None for outcome in outcomes)


def _outcomes_by_type(outcomes: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """
    Index a market's outcomes by the provider's own outcome type.

    Parameters
    ----------
    outcomes : list[dict[str, Any]]
        Outcomes of one market, in provider order.

    Returns
    -------
    dict[str, dict[str, Any]]
        Outcomes keyed by their uppercase type identifier.
    """
    by_type: dict[str, dict[str, Any]] = {}
    for outcome in outcomes:
        by_type.setdefault(_clean_text(outcome.get("type")).upper(), outcome)
    return by_type


def _result_type_order(by_type: dict[str, dict[str, Any]]) -> tuple[str, ...] | None:
    """
    Return the outcome types a result market must carry, in selection order.

    Parameters
    ----------
    by_type : dict[str, dict[str, Any]]
        Outcomes of one market, keyed by type identifier.

    Returns
    -------
    tuple[str, ...] or None
        Home, draw, away for a three-way result; home, away for a two-way one;
        None for any other combination of outcomes.
    """
    present = set(by_type)
    if present == {HOME_OUTCOME_TYPE, AWAY_OUTCOME_TYPE}:
        return (HOME_OUTCOME_TYPE, AWAY_OUTCOME_TYPE)
    if present == {HOME_OUTCOME_TYPE, DRAW_OUTCOME_TYPE, AWAY_OUTCOME_TYPE}:
        return (HOME_OUTCOME_TYPE, DRAW_OUTCOME_TYPE, AWAY_OUTCOME_TYPE)
    return None


def _labels_name_the_result(
    ordered: list[dict[str, Any]],
    home_team: str,
    away_team: str,
) -> bool:
    """
    Report whether ordered outcomes read as a match result.

    Parameters
    ----------
    ordered : list[dict[str, Any]]
        Outcomes ordered home, draw, away.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.

    Returns
    -------
    bool
        True when each side is either its participant or its position label, and
        when the middle outcome is a draw only for a three-way result.
    """
    labels = [_clean_text(outcome.get("label")).casefold() for outcome in ordered]
    if labels[0] not in HOME_LABELS and labels[0] != home_team.casefold():
        return False
    if labels[-1] not in AWAY_LABELS and labels[-1] != away_team.casefold():
        return False
    if len(ordered) == MAX_OUTCOMES:
        return labels[1] in DRAW_LABELS
    return not any(label in DRAW_LABELS for label in labels)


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
        The current decimal price, or None when the outcome is not open or its
        published price is absent or not a usable decimal above one.
    """
    if _clean_text(outcome.get("status")).upper() != OPEN_OUTCOME_STATUS:
        return None
    raw = outcome.get("odds")
    if raw is None:
        return None
    try:
        published = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    if not published.is_finite():
        return None
    price = published / ODDS_SCALE
    return price if price > 1 else None


def _market_quotes(
    outcomes: list[dict[str, Any]],
    context: _EventContext,
) -> list[Quote]:
    """
    Build the quotes of a three-way or two-way result market.

    Parameters
    ----------
    outcomes : list[dict[str, Any]]
        The selected result market's outcomes, ordered home, draw, away.
    context : _EventContext
        Metadata common to every quote of the event.

    Returns
    -------
    list[Quote]
        One quote per outcome, in selection order.
    """
    labels = _result_labels(len(outcomes))
    quotes: list[Quote] = []
    for (selection, display), outcome in zip(labels, outcomes, strict=True):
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
                selection_name=display or _clean_text(outcome.get("label")),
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


def _competition(details: dict[str, Any]) -> str:
    """
    Build the competition name from an event's breadcrumb.

    Parameters
    ----------
    details : dict[str, Any]
        The event document the entry describes.

    Returns
    -------
    str
        Competition name, with the leading sport level omitted because the
        sport is recorded separately.
    """
    labels = [_clean_text(part.get("name")) for part in details.get("path") or []]
    return COMPETITION_SEPARATOR.join(label for label in labels[1:] if label)


def _path_keys(details: dict[str, Any]) -> list[str]:
    """
    Read an event's breadcrumb keys.

    Parameters
    ----------
    details : dict[str, Any]
        The event document the entry describes.

    Returns
    -------
    list[str]
        Term keys from the event's sport down to its competition, with empties
        removed.
    """
    return [
        key
        for key in (
            _clean_text(part.get("termKey")) for part in details.get("path") or []
        )
        if key
    ]


def _event_local_time(details: dict[str, Any]) -> datetime | None:
    """
    Convert an event's UTC kickoff to the provider's local timezone.

    Parameters
    ----------
    details : dict[str, Any]
        The event document the entry describes.

    Returns
    -------
    datetime or None
        The kickoff in the provider's own market timezone, or None when the
        timestamp is missing or unreadable.
    """
    raw = details.get("start")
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


def _date_label(details: dict[str, Any]) -> str | None:
    """
    Read the local kickoff date as a short label.

    Parameters
    ----------
    details : dict[str, Any]
        The event document the entry describes.

    Returns
    -------
    str or None
        Label such as ``Jue 24 dic``, or None when no kickoff is available.
    """
    moment = _event_local_time(details)
    if moment is None:
        return None
    label = f"{WEEKDAY_LABELS[moment.weekday()]} {moment.day} {MONTH_LABELS[moment.month - 1]}"
    return label.capitalize()


def _time_label(details: dict[str, Any]) -> str | None:
    """
    Read the local kickoff time as a short label.

    Parameters
    ----------
    details : dict[str, Any]
        The event document the entry describes.

    Returns
    -------
    str or None
        Label such as ``13:30``, or None when no kickoff is available.
    """
    moment = _event_local_time(details)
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
    Drop repeated quotes caused by one event appearing in several hubs.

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
    PafError
        If the parser rejects the capture.
    """
    try:
        quotes = parser(
            payload,
            source_url=source_url,
            captured_at=captured_at,
            raw_file=raw_file,
        )
    except PafParseError as exc:
        suffix = f" {error_hint}" if error_hint else ""
        raise PafError(f"{exc}{suffix}") from exc
    quotes_path = append_quotes(data_dir, quotes, captured_at, output_format)
    return quotes, quotes_path

