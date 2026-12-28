"""Parse Betfair coupon card documents into normalized result-market quotes.

Betfair publishes its sportsbook through a private GraphQL endpoint, so a
capture holds the provider's own card documents rather than rendered markup.
One card carries one event together with one of its markets:

* ``sportevent`` names the event, its competition, its sport, and its kickoff.
* ``fixture`` names the two participants.
* ``displayRunners.sportsbook.market`` holds the market type, the runners the
  market declares, and the price of every runner.

A result market is recognised by its market type rather than by its outcome
names: the provider also sells ``FULL_TIME_RESULT_-_2_UP``, a result variant
carrying a two-goal advantage whose home, draw, and away outcomes are
structurally identical to a plain result. Only the plain result markets are
modelled - match odds, and the money line the provider serves for basketball
and American football - and every outcome of one must be priced, active, and
unlined.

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
from ...common_functions.sports import is_sport_of_interest
from .errors import BetfairError, BetfairParseError
from .storage import PROVIDER, append_quotes

# What: Timezone the provider's kickoff labels are expressed in.
# Business rule: Betfair publishes UTC kickoff timestamps while quoting Spanish
# local times, so event times must be rendered in the provider's own market
# timezone.
# Format: IANA timezone name.
EVENT_TIMEZONE = "Europe/Madrid"

# What: Market types publishing the genuine, unlined full-match result.
# Business rule: Betfair serves its plain result market as match odds for most
# sports and as a money line for basketball and American football, and only
# those two are result markets; neighbouring types such as
# ``FULL_TIME_RESULT_-_2_UP`` carry a goal advantage and are rejected, so the
# market type - never the outcome names - decides what may be quoted.
# Format: Frozenset of provider market-type slugs.
RESULT_MARKET_TYPES = frozenset({"MATCH_ODDS", "MONEY_LINE"})

# What: Market status of a market that still trades.
# Business rule: A suspended or closed market publishes prices that no longer
# describe the event, so only an open market is quoted.
# Format: Provider market-status slug.
OPEN_MARKET_STATUS = "OPEN"

# What: Runner status of a selection the provider still prices.
# Business rule: A suspended or removed runner leaves the market partially
# priced, which the schema does not model, so the whole market is skipped.
# Format: Provider runner-status slug.
ACTIVE_RUNNER_STATUS = "ACTIVE"

# What: Provider result role to normalized selection identifier.
# Business rule: The provider declares the result role of every runner, which is
# what fixes the home, draw, and away order the quotes must follow.
# Format: Dict of uppercase provider result role to lowercase selection
# identifier.
SELECTION_BY_RESULT_TYPE = {"HOME": "home", "DRAW": "draw", "AWAY": "away"}

# What: Selection identifier of the draw.
# Business rule: A three-way result is the only market carrying this selection.
# Format: Lowercase selection identifier.
DRAW_SELECTION = "draw"

# What: Display name of the draw selection.
# Business rule: Quotes present the draw with the conventional single letter
# instead of a participant name.
# Format: Single uppercase letter.
DRAW_SELECTION_NAME = "X"

# What: Normalized selection identifiers of a result market, in emitted order.
# Business rule: Fixes the home, draw, away order every three-way quote follows,
# so a draw is always the middle selection.
# Format: Tuple of lowercase selection identifiers.
SELECTION_ORDER = ("home", DRAW_SELECTION, "away")

# What: Selection sets a modelled result market may hold.
# Business rule: Only a two-way or three-way result fits the schema, and any
# other set of roles means the market is not a plain result.
# Format: Frozenset of frozensets of lowercase selection identifiers.
RESULT_SELECTIONS = frozenset(
    {
        frozenset({"home", "away"}),
        frozenset({"home", DRAW_SELECTION, "away"}),
    }
)

# What: Handicap a runner of a plain result market must carry.
# Business rule: A non-zero handicap means the runner carries a line, so the
# market is a handicap variant rather than the result.
# Format: Numeric handicap value in goals or points.
ZERO_HANDICAP = 0

# What: Separators between the two participants of an event label.
# Business rule: The label is only split when a card omits its fixture names,
# and the provider uses a different separator per sport.
# Format: Tuple of space-padded separator strings.
PARTICIPANT_SEPARATORS = (" - ", " v ", " vs ")

# What: Betfair sport id to normalized sport identifier.
# Business rule: The provider numbers its sports, and each id must map to the
# stable identifier shared by every provider so quotes stay comparable.
# Format: Dict of integer provider sport id to lowercase sport slug.
SPORT_BY_ID = {
    1: "football",
    2: "tennis",
}

# What: Betfair sport label to normalized sport identifier.
# Business rule: Resolves the sports whose numeric id this provider is not
# verified against, so a coupon still lands on a stable slug.
# Format: Dict of lowercase Spanish sport label to lowercase sport slug.
SPORT_BY_NAME = {
    "fútbol": "football",
    "tenis": "tennis",
    "baloncesto": "basketball",
    "balonmano": "handball",
    "voleibol": "volleyball",
    "hockey hielo": "ice_hockey",
    "béisbol": "baseball",
    "fútbol americano": "american_football",
    "fútbol australiano": "australian_football",
    "fútbol sala": "futsal",
    "bádminton": "badminton",
    "tenis de mesa": "table_tennis",
    "criquet": "cricket",
    "dardos": "darts",
    "snooker": "snooker",
    "rugby": "rugby_union",
    "rugby league": "rugby_league",
    "boxeo": "boxing",
    "mma": "mma",
    "golf": "golf",
    "motor": "motorsport",
    "esports": "esports",
    "ciclismo": "cycling",
    "política": "politics",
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

# What: Separator between the two participants of a normalized event name.
# Business rule: Every provider names an event ``home v away`` so events stay
# comparable across providers.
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


def resolve_sport(sport_id: Any, sport_name: str) -> str:
    """
    Map a Betfair sport id and label to a stable sport identifier.

    Parameters
    ----------
    sport_id : Any
        Provider sport id, such as ``1``.
    sport_name : str
        Provider sport label, such as ``Fútbol``.

    Returns
    -------
    str
        Stable sport identifier, or a slug derived from the label.

    Note
    ----
    The label is the fallback, because the provider numbers its sports but only
    the numbers this provider is verified against are mapped. An unknown sport
    becomes a slug rather than a bare ``unknown``, so a new sport stays
    distinguishable instead of hiding among the rest.
    """
    if isinstance(sport_id, int) and sport_id in SPORT_BY_ID:
        return SPORT_BY_ID[sport_id]
    label = _clean_text(sport_name).lower()
    if label in SPORT_BY_NAME:
        return SPORT_BY_NAME[label]
    return _slugify(label)


def parse_captured_events(
    payload: str,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str = "",
) -> list[Quote]:
    """
    Extract result-market quotes from a captured Betfair payload.

    Parameters
    ----------
    payload : str
        JSON text of the captured coupon card documents.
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
    BetfairParseError
        If no result market can be extracted, or the payload holds a card that
        cannot be read.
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
        raise BetfairParseError(
            "No result-market quotes found. The provider may have changed its "
            f"payload shape or be offering no supported markets.{detail}"
        )
    if errors:
        raise BetfairParseError(
            f"Refusing partial extraction: {len(errors)} malformed card(s). "
            + " | ".join(errors[:3])
        )
    return _deduplicate(quotes)


def _load_coupons(payload: str) -> list[Any]:
    """
    Read the captured payload into its coupon documents.

    Parameters
    ----------
    payload : str
        JSON text of the captured coupon card documents.

    Returns
    -------
    list[Any]
        One document per captured coupon.

    Raises
    ------
    BetfairParseError
        If the payload is not JSON or does not hold a ``coupons`` list.
    """
    try:
        document = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise BetfairParseError(f"Capture is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise BetfairParseError("Capture must be a JSON object")
    coupons = document.get("coupons")
    if not isinstance(coupons, list):
        raise BetfairParseError("Capture must hold a 'coupons' list")
    return coupons


def _collect_quotes(
    coupons: list[Any],
    capture: _CaptureContext,
) -> tuple[list[Quote], list[str]]:
    """
    Build the quotes of every captured coupon, collecting unreadable ones.

    Parameters
    ----------
    coupons : list[Any]
        Captured coupon documents.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    tuple[list[Quote], list[str]]
        Quotes in capture order, and a description of each card that could not
        be read.

    Note
    ----
    An unreadable card is reported rather than skipped silently, so a partial
    extraction is never mistaken for a complete one.
    """
    quotes: list[Quote] = []
    errors: list[str] = []
    for coupon in coupons:
        coupon_quotes, coupon_errors = _coupon_quotes(coupon, capture)
        quotes.extend(coupon_quotes)
        errors.extend(coupon_errors)
    return quotes, errors


def _coupon_quotes(
    coupon: Any,
    capture: _CaptureContext,
) -> tuple[list[Quote], list[str]]:
    """
    Build the quotes of every card captured for one sport coupon.

    Parameters
    ----------
    coupon : Any
        One captured coupon document.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    tuple[list[Quote], list[str]]
        Quotes in capture order, and a description of each card that could not
        be read.
    """
    if not isinstance(coupon, dict):
        return [], []
    cards = coupon.get("cards")
    if not isinstance(cards, list):
        return [], []
    quotes: list[Quote] = []
    errors: list[str] = []
    for card in cards:
        try:
            quotes.extend(_card_quotes(card, capture))
        except BetfairParseError as exc:
            errors.append(f"{_card_label(card)}: {exc}")
    return quotes, errors


def _card_label(card: Any) -> str:
    """
    Read the identifier of a captured card.

    Parameters
    ----------
    card : Any
        One captured card document.

    Returns
    -------
    str
        The card urn, or an empty string when the card carries none.
    """
    if not isinstance(card, dict):
        return ""
    return _clean_text(card.get("urn"))


def _card_quotes(card: Any, capture: _CaptureContext) -> list[Quote]:
    """
    Build the quotes of one captured event card.

    Parameters
    ----------
    card : Any
        One captured card document.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    list[Quote]
        Quotes for the card's result market, or an empty list when the card
        publishes no fully priced result or its sport is out of scope.

    Raises
    ------
    BetfairParseError
        If the card does not name exactly two participants.
    """
    if not isinstance(card, dict):
        raise BetfairParseError("Card must be a JSON object")
    sport = _sport(card)
    if not is_sport_of_interest(sport):
        return []
    market = _market_node(card)
    if not _is_result_market(market):
        return []
    outcomes = _priced_outcomes(market)
    if outcomes is None:
        return []
    home_team, away_team = _participants(card)
    context = _EventContext(
        sport=sport,
        competition=_competition(card),
        event_name=f"{home_team}{EVENT_NAME_SEPARATOR}{away_team}",
        home_team=home_team,
        away_team=away_team,
        date_label=_date_label(card),
        time_label=_time_label(card),
        source_url=capture.source_url,
        captured_at=capture.captured_at,
        raw_file=capture.raw_file,
    )
    return _market_quotes(outcomes, context)


def _market_node(card: dict[str, Any]) -> dict[str, Any]:
    """
    Read the sportsbook market of a card.

    Parameters
    ----------
    card : dict[str, Any]
        One captured card document.

    Returns
    -------
    dict[str, Any]
        The card's sportsbook market, or an empty dict when the card omits it.
    """
    runners = card.get("displayRunners") or {}
    sportsbook = runners.get("sportsbook") or {}
    market = sportsbook.get("market")
    return market if isinstance(market, dict) else {}


def _is_result_market(market: dict[str, Any]) -> bool:
    """
    Report whether a market is an open, pre-match, plain result market.

    Parameters
    ----------
    market : dict[str, Any]
        One captured market document.

    Returns
    -------
    bool
        True when the market type is a plain result market, the market still
        trades, and the provider has not moved it in play.

    Note
    ----
    A coupon keeps showing an event once it starts, so a market the provider
    flags as in play is a live price that must not be reported as a pre-match
    quote.
    """
    return (
        market.get("marketType") in RESULT_MARKET_TYPES
        and market.get("marketStatus") == OPEN_MARKET_STATUS
        and not market.get("inplay")
    )


def _priced_outcomes(market: dict[str, Any]) -> dict[str, dict[str, Any]] | None:
    """
    Read a market's outcomes as priced selections.

    Parameters
    ----------
    market : dict[str, Any]
        One captured market document.

    Returns
    -------
    dict[str, dict[str, Any]] or None
        Priced runner documents keyed by ``home``, ``draw``, and ``away``, or
        None when the market is not a completely priced result market.

    Note
    ----
    A runner without a declared result role, without a current price, suspended,
    withdrawn, or carrying a line makes the whole market unusable rather than
    partial. So does a declared draw that is not priced, because the rest of a
    three-way result is not a moneyline.
    """
    roles = _declared_roles(market)
    outcomes: dict[str, dict[str, Any]] = {}
    for runner in market.get("sportsbookRunners") or []:
        selection = _result_selection(roles, runner)
        if not _is_priced_outcome(runner, selection, outcomes):
            return None
        outcomes[str(selection)] = runner
    declared = {SELECTION_BY_RESULT_TYPE.get(role) for role in roles.values()}
    if DRAW_SELECTION in declared and DRAW_SELECTION not in outcomes:
        return None
    return outcomes if frozenset(outcomes) in RESULT_SELECTIONS else None


def _declared_roles(market: dict[str, Any]) -> dict[Any, str]:
    """
    Read the result role the market declares for each runner.

    Parameters
    ----------
    market : dict[str, Any]
        One captured market document.

    Returns
    -------
    dict[Any, str]
        Provider result role keyed by runner selection id.
    """
    return {
        runner.get("selectionId"): str(runner.get("resultType"))
        for runner in market.get("runners") or []
        if isinstance(runner, dict)
    }


def _result_selection(roles: dict[Any, str], runner: dict[str, Any]) -> str | None:
    """
    Map a runner to the normalized selection of its declared result role.

    Parameters
    ----------
    roles : dict[Any, str]
        Provider result role keyed by runner selection id.
    runner : dict[str, Any]
        One runner the market publishes.

    Returns
    -------
    str or None
        Normalized selection identifier, or None when the runner's role is not
        a result role.
    """
    return SELECTION_BY_RESULT_TYPE.get(roles.get(runner.get("selectionId"), ""))


def _is_priced_outcome(
    runner: dict[str, Any],
    selection: str | None,
    outcomes: dict[str, dict[str, Any]],
) -> bool:
    """
    Report whether a runner can be a priced outcome of a result market.

    Parameters
    ----------
    runner : dict[str, Any]
        One runner the market publishes.
    selection : str or None
        Normalized selection the runner's result role maps to.
    outcomes : dict[str, dict[str, Any]]
        Outcomes already accepted for the market.

    Returns
    -------
    bool
        True when the runner names a further home, draw, or away selection, is
        still active, carries no line, and holds a usable price.
    """
    if selection is None or selection in outcomes:
        return False
    if runner.get("runnerStatus") != ACTIVE_RUNNER_STATUS:
        return False
    if runner.get("handicap") != ZERO_HANDICAP:
        return False
    return _runner_price(runner) is not None


def _runner_price(runner: dict[str, Any]) -> Decimal | None:
    """
    Read the current decimal price of one runner.

    Parameters
    ----------
    runner : dict[str, Any]
        One runner the market publishes.

    Returns
    -------
    Decimal or None
        The current decimal price, or None when it is absent or not a usable
        decimal above one.
    """
    raw = (runner.get("odds") or {}).get("decimal")
    if raw is None:
        return None
    try:
        price = Decimal(str(raw))
    except InvalidOperation:
        return None
    if not price.is_finite() or price <= 1:
        return None
    return price


def _participants(card: dict[str, Any]) -> tuple[str, str]:
    """
    Read the two participant names of a captured card.

    Parameters
    ----------
    card : dict[str, Any]
        One captured card document.

    Returns
    -------
    tuple[str, str]
        Home and away participant names.

    Raises
    ------
    BetfairParseError
        If the card does not name exactly two non-empty participants.

    Note
    ----
    The fixture names the participants explicitly; the event label is only split
    when the fixture omits them.
    """
    names = _fixture_participants(card) or _event_participants(card)
    if len(names) != 2 or not all(names):
        raise BetfairParseError(
            f"Expected two participants in {_event_label(card)!r}"
        )
    return names[0], names[1]


def _fixture_participants(card: dict[str, Any]) -> list[str]:
    """
    Read the participant names the card's fixture declares.

    Parameters
    ----------
    card : dict[str, Any]
        One captured card document.

    Returns
    -------
    list[str]
        Home and away names, or an empty list when the fixture omits them.
    """
    names = (card.get("fixture") or {}).get("runnerNames") or {}
    if not names.get("home") and not names.get("away"):
        return []
    return [_clean_text(names.get("home")), _clean_text(names.get("away"))]


def _event_participants(card: dict[str, Any]) -> list[str]:
    """
    Split the event label of a card into its two participants.

    Parameters
    ----------
    card : dict[str, Any]
        One captured card document.

    Returns
    -------
    list[str]
        Home and away names, or an empty list when the label carries no
        separator.
    """
    label = _event_label(card)
    for separator in PARTICIPANT_SEPARATORS:
        if separator in label:
            home, _, away = label.partition(separator)
            return [_clean_text(home), _clean_text(away)]
    return []


def _event_label(card: dict[str, Any]) -> str:
    """
    Read the event label of a captured card.

    Parameters
    ----------
    card : dict[str, Any]
        One captured card document.

    Returns
    -------
    str
        The provider's own name for the event.
    """
    return _clean_text((card.get("sportevent") or {}).get("name"))


def _competition(card: dict[str, Any]) -> str:
    """
    Read the competition name of a captured card.

    Parameters
    ----------
    card : dict[str, Any]
        One captured card document.

    Returns
    -------
    str
        Competition name, or an empty string when the card omits it.
    """
    competition = (card.get("sportevent") or {}).get("competition") or {}
    return _clean_text(competition.get("name"))


def _sport(card: dict[str, Any]) -> str:
    """
    Resolve the sport of a captured card.

    Parameters
    ----------
    card : dict[str, Any]
        One captured card document.

    Returns
    -------
    str
        Stable sport identifier of the card's sport.
    """
    sport = (card.get("sportevent") or {}).get("sport") or {}
    return resolve_sport(sport.get("sportId"), _clean_text(sport.get("name")))


def _market_quotes(
    outcomes: dict[str, dict[str, Any]],
    context: _EventContext,
) -> list[Quote]:
    """
    Build the quotes of a priced three-way or two-way result market.

    Parameters
    ----------
    outcomes : dict[str, dict[str, Any]]
        Priced runner documents keyed by selection.
    context : _EventContext
        Metadata common to every quote of the event.

    Returns
    -------
    list[Quote]
        One quote per priced outcome, in home, draw, away order.
    """
    market = _market_name(outcomes)
    quotes: list[Quote] = []
    for selection in SELECTION_ORDER:
        runner = outcomes.get(selection)
        if runner is None:
            continue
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
                selection_name=_selection_name(selection, runner),
                odds_decimal=_runner_price(runner),
                in_play=False,
                source_url=context.source_url,
                captured_at=context.captured_at,
                raw_file=context.raw_file,
            )
        )
    return quotes


def _market_name(outcomes: dict[str, dict[str, Any]]) -> str:
    """
    Return the normalized market identifier of a priced result.

    Parameters
    ----------
    outcomes : dict[str, dict[str, Any]]
        Priced runner documents keyed by selection.

    Returns
    -------
    str
        The three-way or two-way market identifier.
    """
    return MARKET_1X2 if DRAW_SELECTION in outcomes else MARKET_MONEYLINE


def _selection_name(selection: str, runner: dict[str, Any]) -> str:
    """
    Read the display name of one priced outcome.

    Parameters
    ----------
    selection : str
        Normalized selection identifier.
    runner : dict[str, Any]
        Priced runner document of that selection.

    Returns
    -------
    str
        The draw's conventional letter, or the name the provider gives the
        participant.
    """
    if selection == DRAW_SELECTION:
        return DRAW_SELECTION_NAME
    return _clean_text(runner.get("name"))


def _event_local_time(card: dict[str, Any]) -> datetime | None:
    """
    Convert an event's UTC kickoff to the provider's local timezone.

    Parameters
    ----------
    card : dict[str, Any]
        One captured card document.

    Returns
    -------
    datetime or None
        The kickoff in the provider's own market timezone, or None when the
        timestamp is missing or unreadable.
    """
    raw = (card.get("sportevent") or {}).get("openDate")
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


def _date_label(card: dict[str, Any]) -> str | None:
    """
    Read the local kickoff date as a short label.

    Parameters
    ----------
    card : dict[str, Any]
        One captured card document.

    Returns
    -------
    str or None
        Label such as ``Jue 24 dic``, or None when no kickoff is available.
    """
    moment = _event_local_time(card)
    if moment is None:
        return None
    label = f"{WEEKDAY_LABELS[moment.weekday()]} {moment.day} {MONTH_LABELS[moment.month - 1]}"
    return label.capitalize()


def _time_label(card: dict[str, Any]) -> str | None:
    """
    Read the local kickoff time as a short label.

    Parameters
    ----------
    card : dict[str, Any]
        One captured card document.

    Returns
    -------
    str or None
        Label such as ``20:00``, or None when no kickoff is available.
    """
    moment = _event_local_time(card)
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
        Lowercase underscore-separated slug, the form the shared sport
        identifiers use, or ``unknown`` when nothing is left.
    """
    slug = "_".join(part for part in value.replace("/", " ").split() if part)
    return slug or "unknown"


def _deduplicate(quotes: list[Quote]) -> list[Quote]:
    """
    Drop repeated quotes caused by one event appearing in several coupons.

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
    BetfairError
        If the parser rejects the capture.
    """
    try:
        quotes = parser(
            payload,
            source_url=source_url,
            captured_at=captured_at,
            raw_file=raw_file,
        )
    except BetfairParseError as exc:
        suffix = f" {error_hint}" if error_hint else ""
        raise BetfairError(f"{exc}{suffix}") from exc
    quotes_path = append_quotes(data_dir, quotes, captured_at, output_format)
    return quotes, quotes_path

