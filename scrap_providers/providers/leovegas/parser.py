"""Parse LeoVegas pre-match coupons into normalized result-market quotes.

LeoVegas publishes its sportsbook through the platform's own offering API, so a
capture holds that platform's JSON documents rather than rendered markup. One
document per coupon carries every event the listing currently prices, and each
event carries the offers the provider currently publishes:

* ``event`` names the two participants, the kickoff, and the breadcrumb the
  competition is built from, plus the state of the fixture.
* ``betOffers`` lists the priced offers, each with its own ordered outcomes.

A result market is recognised structurally rather than by a market label: the
offer must be the provider's declared match offer, its outcomes must be the
full-match result of the two participants, and a third outcome must be the draw
between them. Spreads and totals carry a line, which the schema does not model,
so any offer whose outcomes carry one is skipped. An offer with a suspended
outcome is skipped whole rather than partly, and so is a fixture the provider
has already started, because the quotes describe pre-match prices only.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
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
from .errors import LeovegasError, LeovegasParseError
from .storage import PROVIDER, append_quotes

# What: Timezone the provider's kickoff labels are rendered in.
# Business rule: The platform publishes UTC timestamps while quoting a Spanish
# market, so event times must be rendered in the provider's own timezone.
# Format: IANA timezone name.
EVENT_TIMEZONE = "Europe/Madrid"

# What: Offer type the provider declares for the match result.
# Business rule: The platform publishes spreads under another type and totals
# under a third, so the declared match type narrows the candidate offers before
# they are verified structurally.
# Format: Integer offer-type identifier.
RESULT_OFFER_TYPE_ID = 2

# What: Outcome type of the home side of an offer.
# Business rule: The home selection is the first outcome of a result offer,
# whatever the rest of the offer holds.
# Format: Platform outcome-type code.
HOME_OUTCOME_TYPE = "OT_ONE"

# What: Outcome type of the draw of an offer.
# Business rule: A three-way result carries this type between the two sides,
# while a two-way result does not carry it at all.
# Format: Platform outcome-type code.
DRAW_OUTCOME_TYPE = "OT_CROSS"

# What: Outcome type of the away side of an offer.
# Business rule: The away selection is the last outcome of a result offer,
# whatever the rest of the offer holds.
# Format: Platform outcome-type code.
AWAY_OUTCOME_TYPE = "OT_TWO"

# What: Outcome types a two-way result offer must carry.
# Business rule: Fixes the exact type set of a moneyline offer so a spread,
# whose outcomes share these types, is rejected by the line check instead.
# Format: Frozenset of platform outcome-type codes.
TWO_WAY_OUTCOME_TYPES = frozenset({HOME_OUTCOME_TYPE, AWAY_OUTCOME_TYPE})

# What: Outcome types a three-way result offer must carry.
# Business rule: Fixes the exact type set of a 1X2 offer so an offer naming a
# different middle outcome is never read as a result.
# Format: Frozenset of platform outcome-type codes.
THREE_WAY_OUTCOME_TYPES = frozenset(
    {HOME_OUTCOME_TYPE, DRAW_OUTCOME_TYPE, AWAY_OUTCOME_TYPE}
)

# What: Offered outcome counts of a modelled result market.
# Business rule: Only a two-way or three-way result fits the schema.
# Format: Inclusive integer bounds on the outcome count.
MIN_OUTCOMES = 2
MAX_OUTCOMES = 3

# What: Reading order of the outcome types of a result offer.
# Business rule: The platform publishes the outcomes in its own order, so the
# sides are ordered home, draw, away before any selection is assigned.
# Format: Dict of platform outcome-type code to its zero-based position.
OUTCOME_TYPE_ORDER = {
    HOME_OUTCOME_TYPE: 0,
    DRAW_OUTCOME_TYPE: 1,
    AWAY_OUTCOME_TYPE: 2,
}

# What: Key of the capture holding the coupon documents the walk collected.
# Business rule: The parser reads this key, and the capture walk writes it.
# Format: Lowercase object key.
COUPONS_SECTION = "coupons"

# What: Ordinal label of the home side of a result offer.
# Business rule: Some sports label the sides with their ordinal instead of the
# participant name, so the ordinal counts as naming that side.
# Format: Single-character label.
HOME_ORDINAL_LABEL = "1"

# What: Ordinal label of the away side of a result offer.
# Business rule: Some sports label the sides with their ordinal instead of the
# participant name, so the ordinal counts as naming that side.
# Format: Single-character label.
AWAY_ORDINAL_LABEL = "2"

# What: Label of the draw of a three-way result offer.
# Business rule: The draw is displayed as this conventional label in the
# normalized quote, and the provider's own draw outcome carries it too.
# Format: Single-character label.
DRAW_LABEL = "X"

# What: Outcome status the provider reports for a price that can be taken.
# Business rule: A suspended or closed outcome means the whole offer is
# unusable, because the schema requires every outcome to be priced.
# Format: Uppercase platform status code.
OPEN_STATUS = "OPEN"

# What: Event state the provider reports before the fixture starts.
# Business rule: Quotes describe pre-match prices, so a fixture the provider
# has already started is skipped rather than reported as in-play.
# Format: Uppercase platform state code.
PRE_MATCH_STATE = "NOT_STARTED"

# What: Period the provider reports for the full-match offer.
# Business rule: The same offer type can be published per period, and only the
# full-match period describes the result of the fixture. A result that counts
# overtime extends this code, as in ``FULL_TIME_OVERTIME``.
# Format: Uppercase platform period code.
FULL_TIME_PERIOD = "FULL_TIME"

# What: Criterion labels of match offers that are not the full-match result.
# Business rule: Many sports publish their result without a period code, so a
# part of the match, a draw-no-bet, a qualification, or a whole series can only
# be told apart by the provider's own English criterion label.
# Format: Case-insensitive pattern searched in the English label.
OTHER_RESULT_LABEL = re.compile(
    r"\b(?:\d+(?:st|nd|rd|th)|first|second|third|fourth|half|quarter"
    r"|(?:set|period|map|game|frame|leg|round|innings?)\s+\d+"
    r"|draw no bet|rest of|series|qualify|advance|trophy)\b",
    re.IGNORECASE,
)

# What: Divisor turning a provider price into decimal odds.
# Business rule: The platform publishes prices as thousandths of the decimal
# odds the schema expects.
# Format: Integer divisor.
PRICE_SCALE = 1000

# What: Smallest provider price a priced outcome may carry.
# Business rule: Decimal odds must exceed one, and this platform price equals
# odds of exactly one, so it marks the excluded lower bound.
# Format: Integer price in thousandths.
MIN_PRICE_MILLI = 1000

# What: LeoVegas sport code to normalized sport identifier.
# Business rule: The platform exposes its own sport codes, which must map to the
# stable identifiers shared by every provider so quotes stay comparable.
# Format: Dict of uppercase provider sport code to lowercase sport slug.
SPORT_BY_CODE = {
    "FOOTBALL": "football",
    "BASKETBALL": "basketball",
    "TENNIS": "tennis",
    "TABLE_TENNIS": "table_tennis",
    "VOLLEYBALL": "volleyball",
    "HANDBALL": "handball",
    "ICE_HOCKEY": "ice_hockey",
    "AMERICAN_FOOTBALL": "american_football",
    "BASEBALL": "baseball",
    "CRICKET": "cricket",
    "RUGBY_LEAGUE": "rugby_league",
    "RUGBY_UNION": "rugby_union",
    "SNOOKER": "snooker",
    "DARTS": "darts",
    "BOXING": "boxing",
    "MARTIAL_ARTS": "mma",
    "GOLF": "golf",
    "BOWLING": "bowling",
    "CYCLING": "cycling",
    "FORMULA_1": "formula_1",
    "MOTORSPORTS": "motorsport",
    "WINTERSPORTS": "winter_sports",
    "GAELIC_SPORTS": "gaelic_sports",
    "YACHTING": "sailing",
    "SPORTS_ENTERTAINMENT": "wwe_pro_wrestling",
    "OLYMPIC_GAMES": "olympic_games",
    "ESPORTS": "esports",
}

# What: Root breadcrumb key to normalized sport identifier.
# Business rule: The platform reports some codes that name a game, such as
# ``DOTA``, rather than a sport, so an unmapped code is resolved from the
# breadcrumb. Only keys that differ from the shared identifier are listed.
# Format: Dict of lowercase breadcrumb key to lowercase sport slug.
SPORT_BY_PATH_KEY = {
    "australian_rules": "australian_football",
    "ufc_mma": "mma",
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

# What: Label separator between an event's breadcrumb levels below the sport.
# Business rule: The platform splits sport, country, and competition into path
# levels, which read as one competition when joined.
# Format: Space-padded separator string.
COMPETITION_SEPARATOR = " - "

# What: Separator between the two participants of a normalized event name.
# Business rule: Every provider normalizes a head-to-head fixture the same way
# so the same event is comparable across providers.
# Format: Space-padded separator string.
EVENT_NAME_SEPARATOR = " v "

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


def resolve_sport(sport_code: str, path_key: str = "") -> str:
    """
    Map a LeoVegas sport code to a stable sport identifier.

    Parameters
    ----------
    sport_code : str
        Platform sport code, such as ``FOOTBALL``.
    path_key : str
        Root breadcrumb key of the event, used when the code is not mapped.

    Returns
    -------
    str
        Stable sport identifier, or a slug derived from the key or the code.

    Note
    ----
    An unknown code becomes a slug rather than a bare ``unknown``, so a new
    sport stays distinguishable instead of hiding among the rest.
    """
    code = _clean_text(sport_code).upper()
    if code in SPORT_BY_CODE:
        return SPORT_BY_CODE[code]
    key = _clean_text(path_key).lower()
    return SPORT_BY_PATH_KEY.get(key) or _slugify(key or code.lower())


def _event_sport(event: dict[str, Any]) -> str:
    """
    Read the normalized sport of an event.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event document.

    Returns
    -------
    str
        Stable sport identifier.
    """
    path = event.get("path") or [{}]
    # The platform files virtual football below real football, with its sport code.
    if any(part.get("termKey") == "esports_football" for part in path):
        return "esports_football"
    return resolve_sport(event.get("sport"), path[0].get("termKey"))


def parse_captured_events(
    payload: str,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str = "",
) -> list[Quote]:
    """
    Extract result-market quotes from a captured LeoVegas payload.

    Parameters
    ----------
    payload : str
        JSON text of the captured coupon documents, keyed by coupon path.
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
    LeovegasParseError
        If no result market can be extracted, or the payload holds a coupon
        document that cannot be read.
    """
    coupons = _load_coupons(payload)
    capture = _CaptureContext(
        source_url=source_url,
        captured_at=captured_at,
        raw_file=raw_file,
    )
    quotes, errors = _collect_quotes(coupons, capture)
    if not quotes:
        detail = f" First error: {errors[0]}" if errors else ""
        raise LeovegasParseError(
            "No result-market quotes found. The provider may have changed its "
            f"payload shape or be offering no supported markets.{detail}"
        )
    if errors:
        raise LeovegasParseError(
            f"Refusing partial extraction: {len(errors)} unusable coupon(s). "
            + " | ".join(errors[:3])
        )
    return _deduplicate(quotes)


def _load_coupons(payload: str) -> dict[str, Any]:
    """
    Read the captured payload into the coupon documents it holds.

    Parameters
    ----------
    payload : str
        JSON text of the capture.

    Returns
    -------
    dict[str, Any]
        Coupon document by the coupon path it was captured from.

    Raises
    ------
    LeovegasParseError
        If the payload is not JSON or does not hold a coupons mapping.
    """
    try:
        document = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise LeovegasParseError(f"Capture is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise LeovegasParseError("Capture must be a JSON object")
    coupons = document.get(COUPONS_SECTION)
    if not isinstance(coupons, dict):
        raise LeovegasParseError(f"Capture must hold a '{COUPONS_SECTION}' mapping")
    return coupons


def _collect_quotes(
    coupons: dict[str, Any],
    capture: _CaptureContext,
) -> tuple[list[Quote], list[str]]:
    """
    Build the quotes of every captured coupon document.

    Parameters
    ----------
    coupons : dict[str, Any]
        Coupon documents keyed by the path they were captured from.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    tuple[list[Quote], list[str]]
        Quotes in capture order, and a description of each coupon that could not
        be read.

    Note
    ----
    An unreadable coupon document is reported rather than skipped silently, so a
    partial extraction is never mistaken for a complete one.
    """
    quotes: list[Quote] = []
    errors: list[str] = []
    for coupon_path, document in coupons.items():
        coupon_quotes, coupon_errors = _coupon_quotes(coupon_path, document, capture)
        quotes.extend(coupon_quotes)
        errors.extend(coupon_errors)
    return quotes, errors


def _coupon_quotes(
    coupon_path: str,
    document: Any,
    capture: _CaptureContext,
) -> tuple[list[Quote], list[str]]:
    """
    Build the quotes of every event one captured coupon document holds.

    Parameters
    ----------
    coupon_path : str
        Path the coupon was captured from.
    document : Any
        One captured coupon document.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    tuple[list[Quote], list[str]]
        Quotes in capture order, and a description of each event that could not
        be read, labelled with its coupon path.
    """
    quotes: list[Quote] = []
    errors: list[str] = []
    for entry in _event_entries(document):
        try:
            quotes.extend(_event_quotes(entry, capture))
        except LeovegasParseError as exc:
            errors.append(f"[{coupon_path}] {exc}")
    return quotes, errors


def _event_entries(document: Any) -> list[Any]:
    """
    Read the events of one captured coupon document.

    Parameters
    ----------
    document : Any
        One captured coupon document.

    Returns
    -------
    list[Any]
        Event entries of the document, or an empty list when the document does
        not hold a list of them.
    """
    if not isinstance(document, dict):
        return []
    events = document.get("events")
    return events if isinstance(events, list) else []


def _event_quotes(entry: Any, capture: _CaptureContext) -> list[Quote]:
    """
    Build the quotes of one event's full-match result markets.

    Parameters
    ----------
    entry : Any
        One captured event entry.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    list[Quote]
        Quotes for the event's result markets, or an empty list when the event
        is not a pre-match head-to-head fixture of a sport in scope or offers no
        fully priced result.

    Raises
    ------
    LeovegasParseError
        If the entry does not hold an event document.

    Note
    ----
    The coupon of a sport can also carry events without two participants, which
    offer no result market and are therefore skipped rather than reported.
    """
    event = _pre_match_event(entry)
    if event is None or not is_sport_of_interest(_event_sport(event)):
        return []
    participants = _participants(event)
    if participants is None:
        return []
    home_team, away_team = participants
    context = _event_context(event, home_team, away_team, capture)
    return [
        quote
        for offer in _result_offers(entry, home_team, away_team)
        for quote in _market_quotes(offer, context)
    ]


def _pre_match_event(entry: Any) -> dict[str, Any] | None:
    """
    Read the event of one captured entry when it has not started yet.

    Parameters
    ----------
    entry : Any
        One captured event entry.

    Returns
    -------
    dict[str, Any] or None
        The event document of a fixture that has not started, or None when the
        entry holds no event document or the fixture already started.

    Raises
    ------
    LeovegasParseError
        If the entry does not hold an event document.
    """
    event = entry.get("event") if isinstance(entry, dict) else None
    if not isinstance(event, dict):
        raise LeovegasParseError("Event entry does not hold an event document")
    return event if event.get("state") == PRE_MATCH_STATE else None


def _event_context(
    event: dict[str, Any],
    home_team: str,
    away_team: str,
    capture: _CaptureContext,
) -> _EventContext:
    """
    Build the metadata every quote of one event shares.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event document.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    _EventContext
        Sport, competition, participants, kickoff, and provenance of the event.
    """
    return _EventContext(
        sport=_event_sport(event),
        competition=_competition(event),
        event_name=f"{home_team}{EVENT_NAME_SEPARATOR}{away_team}",
        home_team=home_team,
        away_team=away_team,
        date_label=_date_label(event),
        time_label=_time_label(event),
        source_url=capture.source_url,
        captured_at=capture.captured_at,
        raw_file=capture.raw_file,
    )


def _participants(event: dict[str, Any]) -> tuple[str, str] | None:
    """
    Read the two participant names of an event.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event document.

    Returns
    -------
    tuple[str, str] or None
        Home and away participant names, or None when the event does not name
        two participants.
    """
    names = (
        _clean_text(event.get("homeName")),
        _clean_text(event.get("awayName")),
    )
    if not all(names):
        return None
    return names[0], names[1]


def _result_offers(
    entry: dict[str, Any],
    home_team: str,
    away_team: str,
) -> list[dict[str, Any]]:
    """
    Select the full-match result offers of an event.

    Parameters
    ----------
    entry : dict[str, Any]
        One captured event entry.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.

    Returns
    -------
    list[dict[str, Any]]
        At most one three-way and one two-way result offer covering the whole
        match, or an empty list when the event offers none fully priced.

    Note
    ----
    The offer type alone is not trusted: every candidate is verified as the
    full-match result of the two participants. A match can price both a
    three-way and a two-way result; when several of one kind qualify, the offer
    declared for the full-match period wins.
    """
    candidates = [
        offer
        for offer in entry.get("betOffers") or []
        if _is_result_offer(offer, home_team, away_team)
    ]
    candidates.sort(key=_offer_priority)
    offers: dict[int, dict[str, Any]] = {}
    for offer in candidates:
        offers.setdefault(len(offer["outcomes"]), offer)
    return list(offers.values())


def _offer_priority(offer: dict[str, Any]) -> tuple[int, int]:
    """
    Rank a result offer so the most complete one sorts first.

    Parameters
    ----------
    offer : dict[str, Any]
        One captured result offer.

    Returns
    -------
    tuple[int, int]
        Sort key preferring the full-match period, then the greater number of
        priced outcomes.
    """
    lifetime = (offer.get("criterion") or {}).get("lifetime")
    return (0 if lifetime == FULL_TIME_PERIOD else 1, -len(offer.get("outcomes") or []))


def _covers_full_match(offer: dict[str, Any]) -> bool:
    """
    Report whether an offer settles on the result of the whole match.

    Parameters
    ----------
    offer : dict[str, Any]
        One captured offer.

    Returns
    -------
    bool
        True when the declared period, if any, is the full match with or without
        overtime, and the criterion label names no other result.
    """
    criterion = offer.get("criterion") or {}
    lifetime = _clean_text(criterion.get("lifetime")).upper()
    if lifetime and not lifetime.startswith(FULL_TIME_PERIOD):
        return False
    return not OTHER_RESULT_LABEL.search(_clean_text(criterion.get("englishLabel")))


def _is_result_offer(offer: Any, home_team: str, away_team: str) -> bool:
    """
    Report whether an offer is a fully priced match result.

    Parameters
    ----------
    offer : Any
        One captured offer.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.

    Returns
    -------
    bool
        True when the offer is declared as a full-match offer, prices two or three
        outcomes that name the two participants, and carries a draw only when it
        has three outcomes.
    """
    if not isinstance(offer, dict) or _offer_type_id(offer) != RESULT_OFFER_TYPE_ID:
        return False
    if not _covers_full_match(offer):
        return False
    outcomes = _priced_outcomes(offer)
    if outcomes is None or not _has_result_types(outcomes):
        return False
    return _sides_match_result(outcomes, home_team, away_team)


def _has_result_types(outcomes: list[dict[str, Any]]) -> bool:
    """
    Report whether priced outcomes carry a result's exact outcome types.

    Parameters
    ----------
    outcomes : list[dict[str, Any]]
        Outcomes of one offer, ordered home, draw, away.

    Returns
    -------
    bool
        True when the outcomes carry exactly the types a two-way or three-way
        result is built from.
    """
    types = frozenset(_outcome_type(outcome) for outcome in outcomes)
    return types == _required_outcome_types(len(outcomes))


def _sides_match_result(
    outcomes: list[dict[str, Any]],
    home_team: str,
    away_team: str,
) -> bool:
    """
    Report whether ordered outcomes read as the result of two participants.

    Parameters
    ----------
    outcomes : list[dict[str, Any]]
        Outcomes of one offer, ordered home, draw, away.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.

    Returns
    -------
    bool
        True when each side is its own participant, and when the middle outcome
        is a draw only for a three-way result.

    Note
    ----
    A spread repeats the two participants, so the caller rejects lined offers
    before this check; identity alone would not separate them.
    """
    if not _names_side(outcomes[0], home_team, HOME_ORDINAL_LABEL):
        return False
    if not _names_side(outcomes[-1], away_team, AWAY_ORDINAL_LABEL):
        return False
    if _names_participant(outcomes[0], away_team) or _names_participant(outcomes[-1], home_team):
        return False
    return all(_is_draw_outcome(outcome) for outcome in outcomes[1:-1])


def _required_outcome_types(outcome_count: int) -> frozenset[str]:
    """
    Return the outcome types a result offer must carry.

    Parameters
    ----------
    outcome_count : int
        Number of priced outcomes in the offer.

    Returns
    -------
    frozenset[str]
        The three-way type set for a three-outcome offer, the two-way type set
        otherwise.
    """
    return THREE_WAY_OUTCOME_TYPES if outcome_count == MAX_OUTCOMES else TWO_WAY_OUTCOME_TYPES


def _priced_outcomes(offer: dict[str, Any]) -> list[dict[str, Any]] | None:
    """
    Read an offer's outcomes when it is completely priced.

    Parameters
    ----------
    offer : dict[str, Any]
        One captured offer.

    Returns
    -------
    list[dict[str, Any]] or None
        Outcomes ordered home, draw, away, or None when the offer is not a fully
        priced two- or three-way market of modelled outcome types.

    Note
    ----
    An outcome without a current price, one carrying a line, or one the provider
    has suspended makes the whole offer unusable rather than partial.
    """
    outcomes = sorted(
        offer.get("outcomes") or [],
        key=lambda outcome: OUTCOME_TYPE_ORDER.get(_outcome_type(outcome), 99),
    )
    if not MIN_OUTCOMES <= len(outcomes) <= MAX_OUTCOMES:
        return None
    if any(_outcome_type(outcome) not in OUTCOME_TYPE_ORDER for outcome in outcomes):
        return None
    if any(outcome.get("line") for outcome in outcomes):
        return None
    if any(outcome.get("status") != OPEN_STATUS for outcome in outcomes):
        return None
    if any(_outcome_odds(outcome) is None for outcome in outcomes):
        return None
    return outcomes


def _outcome_type(outcome: Any) -> str:
    """
    Read the type of one captured outcome.

    Parameters
    ----------
    outcome : Any
        One captured outcome.

    Returns
    -------
    str
        Platform outcome-type code, or an empty string when it is absent.
    """
    if not isinstance(outcome, dict):
        return ""
    return _clean_text(outcome.get("type")).upper()


def _outcome_odds(outcome: dict[str, Any]) -> Decimal | None:
    """
    Read the current decimal price of one outcome.

    Parameters
    ----------
    outcome : dict[str, Any]
        One captured outcome.

    Returns
    -------
    Decimal or None
        The current decimal price, or None when it is absent or not a usable
        integer price above one.
    """
    raw = outcome.get("odds")
    if not isinstance(raw, int) or raw <= MIN_PRICE_MILLI:
        return None
    return Decimal(raw) / PRICE_SCALE


def _names_side(outcome: dict[str, Any], team: str, ordinal: str) -> bool:
    """
    Report whether an outcome stands for one side of a result.

    Parameters
    ----------
    outcome : dict[str, Any]
        One captured outcome.
    team : str
        Participant name the side must refer to.
    ordinal : str
        Ordinal label the provider uses for that side.

    Returns
    -------
    bool
        True when the outcome names the participant, or labels the side with the
        ordinal alone.

    Note
    ----
    Sports differ: some label the sides ``1`` and ``2`` and repeat the
    participants, others label the sides with the participant names.
    """
    fields = _naming_fields(outcome)
    if any(field.casefold() == team.casefold() for field in fields):
        return True
    return bool(fields) and all(field == ordinal for field in fields)


def _names_participant(outcome: dict[str, Any], team: str) -> bool:
    """
    Report whether an outcome is labelled as one participant.

    Parameters
    ----------
    outcome : dict[str, Any]
        One captured outcome.
    team : str
        Participant name to compare against.

    Returns
    -------
    bool
        True when any of the outcome's labels equals the participant name.
    """
    return any(field.casefold() == team.casefold() for field in _naming_fields(outcome))


def _naming_fields(outcome: dict[str, Any]) -> list[str]:
    """
    Read the labels an outcome can be identified by.

    Parameters
    ----------
    outcome : dict[str, Any]
        One captured outcome.

    Returns
    -------
    list[str]
        Non-empty labels of the outcome, in preference order.

    Note
    ----
    The platform names an outcome through any of three fields and omits the
    others, so all three are read.
    """
    fields = [
        _clean_text(outcome.get(field))
        for field in ("participant", "label", "englishLabel")
    ]
    return [field for field in fields if field]


def _is_draw_outcome(outcome: dict[str, Any]) -> bool:
    """
    Report whether an outcome is the draw of a three-way result.

    Parameters
    ----------
    outcome : dict[str, Any]
        One captured outcome.

    Returns
    -------
    bool
        True when the outcome is typed as the draw and is labelled as the
        conventional ``X`` rather than as a participant.
    """
    if _outcome_type(outcome) != DRAW_OUTCOME_TYPE:
        return False
    return any(field.casefold() == DRAW_LABEL.casefold() for field in _naming_fields(outcome))


def _offer_type_id(offer: dict[str, Any]) -> int | None:
    """
    Read the declared type of one captured offer.

    Parameters
    ----------
    offer : dict[str, Any]
        One captured offer.

    Returns
    -------
    int or None
        The offer-type identifier, or None when it is absent.
    """
    offer_type = offer.get("betOfferType")
    if not isinstance(offer_type, dict):
        return None
    offer_type_id = offer_type.get("id")
    return offer_type_id if isinstance(offer_type_id, int) else None


def _market_quotes(offer: dict[str, Any], context: _EventContext) -> list[Quote]:
    """
    Build the quotes of a three-way or two-way result offer.

    Parameters
    ----------
    offer : dict[str, Any]
        The selected result offer.
    context : _EventContext
        Metadata common to every quote of the event.

    Returns
    -------
    list[Quote]
        One quote per outcome, in selection order.
    """
    outcomes = _priced_outcomes(offer) or []
    quotes: list[Quote] = []
    for (selection, selection_name), outcome in zip(
        _result_selections(len(outcomes), context),
        outcomes,
        strict=True,
    ):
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
                selection_name=selection_name,
                odds_decimal=_outcome_odds(outcome),
                in_play=False,
                source_url=context.source_url,
                captured_at=context.captured_at,
                raw_file=context.raw_file,
            )
        )
    return quotes


def _result_selections(
    outcome_count: int,
    context: _EventContext,
) -> tuple[tuple[str, str], ...]:
    """
    Return the selections a result market emits, with their display names.

    Parameters
    ----------
    outcome_count : int
        Number of priced outcomes in the offer.
    context : _EventContext
        Metadata of the event the offer belongs to.

    Returns
    -------
    tuple[tuple[str, str], ...]
        Ordered pairs of selection identifier and display name.
    """
    if outcome_count == MAX_OUTCOMES:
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
        Number of priced outcomes in the offer.

    Returns
    -------
    str
        The two-way or three-way market identifier.
    """
    return MARKET_1X2 if outcome_count == MAX_OUTCOMES else MARKET_MONEYLINE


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
        Competition name, with the leading sport level omitted because the sport
        is recorded separately.
    """
    labels = [_clean_text(level.get("name")) for level in event.get("path") or []]
    return COMPETITION_SEPARATOR.join(label for label in labels[1:] if label)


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
    raw = event.get("start")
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
        Label such as ``16:00``, or None when no kickoff is available.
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
    LeovegasError
        If the parser rejects the capture.
    """
    try:
        quotes = parser(
            payload,
            source_url=source_url,
            captured_at=captured_at,
            raw_file=raw_file,
        )
    except LeovegasParseError as exc:
        suffix = f" {error_hint}" if error_hint else ""
        raise LeovegasError(f"{exc}{suffix}") from exc
    quotes_path = append_quotes(data_dir, quotes, captured_at, output_format)
    return quotes, quotes_path

