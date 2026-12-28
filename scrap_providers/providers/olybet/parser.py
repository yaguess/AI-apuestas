"""Parse captured OlyBet pre-match result markets into normalized quotes.

OlyBet runs on Sportradar's Sportnco platform, which serves its sportsbook as a
Vue application fed by the platform's own component endpoint. A capture holds
the provider's event documents exactly as the app received them, so one document
carries every market the provider prices for one event:

* ``actors`` names the two participants, each typed ``home`` or ``away``.
* ``state`` tells a pre-match event (``pm``) apart from one already in play.
* ``markets`` lists the priced markets, each carrying its own
  ``selection_order_type`` and one ``bets`` entry with ordered ``selections``.

The result market is recognised through the provider's own declaration rather
than by its position: the selection order type must be ``1x2`` or ``moneyline``
and the question must be the plain full-match winner question. The provider also
publishes winner markets for a single half, for a super series, for a handicap
line, and for "draw no bet", and those carry distinct labels so they never
qualify. Sports that can only settle a winner after overtime, such as basketball
and American football, publish their match winner with the overtime wording, and
that wording is the match result for those sports. A market is only used when
every selection is priced.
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
from ...common_functions.links import event_page_url
from ...common_functions.models import Quote
from ...common_functions.sports import is_sport_of_interest
from .errors import OlybetError, OlybetParseError
from .storage import PROVIDER, append_quotes

# What: Timezone the provider's kickoff labels are expressed in.
# Business rule: OlyBet quotes Spanish local times, so event times must be
# rendered in the provider's own market timezone.
# Format: IANA timezone name.
EVENT_TIMEZONE = "Europe/Madrid"

# What: Event state marking a pre-match event.
# Business rule: The same document shape describes in-play events, which the
# schema does not model, so only this state is accepted.
# Format: Lowercase provider state code.
PREMATCH_STATE = "pm"

# What: Provider selection order types declaring a result market.
# Business rule: The provider states whether the market is a three-way (``1x2``)
# or a two-way (``moneyline``) winner market, so the declaration decides the
# shape instead of the outcome count.
# Format: Frozenset of lowercase provider market type codes.
RESULT_MARKET_TYPES = frozenset({"1x2", "moneyline"})

# What: Provider question labels naming the full-match result.
# Business rule: The provider prices several winner markets per event (half,
# overtime, series, handicap, draw no bet), so only the plain match-winner
# questions qualify: the regulation winner, the winner a sport can only settle
# after overtime, extra innings, or penalties, the fight result, and cricket's
# three-way winner. A fight winner is the one market accepted although a draw
# voids it, because that is how a two-way fight is settled and martial arts sell
# no other result. A super series, a half, or a line states a different
# settlement and never qualifies.
# Format: Frozenset of exact Spanish question labels.
RESULT_MARKET_LABELS = frozenset(
    {
        "¿Quién ganará el partido?",
        "¿Quién ganará el partido? (Prórroga incluida)",
        "¿Quién ganará el partido? (extra inning incluido)",
        "Resultado del partido",
        "Ganador (incl. prórroga y penaltis)",
        "Resultado del combate",
        "Ganador del combate (Empate anula apuesta)",
        "Ganador del partido (3 opciones)",
    }
)

# What: Draw label used by the provider's three-way result markets.
# Business rule: A three-way result is recognised by a middle selection labelled
# with this word, which never names a participant.
# Format: Frozenset of lowercase Spanish labels.
DRAW_LABELS = frozenset({"empate"})

# What: Minimum and maximum selection counts of a modelled market.
# Business rule: Only a two-way or three-way result fits the schema.
# Format: Inclusive integer bounds on the selection count.
MIN_OUTCOMES = 2
MAX_OUTCOMES = 3

# What: Provider sport id to normalized sport identifier.
# Business rule: The provider numbers its sports, and the ids must map to the
# stable identifiers shared by every provider so quotes stay comparable.
# Format: Dict of integer provider sport id to lowercase sport slug.
SPORT_BY_ID = {
    1: "australian_football",
    3: "baseball",
    4: "basketball",
    7: "american_football",
    8: "futsal",
    9: "handball",
    10: "ice_hockey",
    12: "rugby_union",
    13: "football",
    14: "volleyball",
    16: "cycling",
    17: "darts",
    18: "golf",
    19: "motorsport",
    20: "snooker",
    21: "tennis",
    22: "alpine_skiing",
    23: "boxing",
    26: "table_tennis",
    38: "rugby_league",
    44: "cricket",
    63: "biathlon",
    71: "special",
    78: "mma",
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

# What: Label separator between an event's country and competition.
# Business rule: The provider files an event under a country and a competition,
# which read as one competition when joined.
# Format: Space-padded separator string.
COMPETITION_SEPARATOR = " - "

# What: Capture key holding the component payloads, grouped by page route.
# Business rule: The capture files each component payload under the route the
# app requested it for, so provenance survives into the quotes.
# Format: Lowercase object key.
PAGES_KEY = "pages"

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
    event_url : str or None
        Provider page of the match, when the event links to it.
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
    event_url: str | None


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


def resolve_sport(sport_id: Any, sport_label: str) -> str:
    """
    Map an OlyBet sport id to a stable sport identifier.

    Parameters
    ----------
    sport_id : Any
        Provider sport id, such as ``13``.
    sport_label : str
        Provider sport label, used when the id is not known.

    Returns
    -------
    str
        Stable sport identifier, or a slug derived from the provider label.

    Note
    ----
    An unknown id becomes a slug rather than a bare ``unknown``, so a new sport
    stays distinguishable instead of hiding among the rest.
    """
    key = _as_int(sport_id)
    if key in SPORT_BY_ID:
        return SPORT_BY_ID[key]
    return _slugify(_clean_text(sport_label).lower())


def _as_int(value: Any) -> int | None:
    """
    Read a provider identifier as an integer.

    Parameters
    ----------
    value : Any
        Raw identifier taken from the payload.

    Returns
    -------
    int or None
        The identifier as an integer, or None when it is absent or not numeric.
    """
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_captured_events(
    payload: str,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str = "",
) -> list[Quote]:
    """
    Extract result-market quotes from a captured OlyBet payload.

    Parameters
    ----------
    payload : str
        JSON text of the captured component payloads, keyed by page route.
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
    OlybetParseError
        If the payload is not a capture, or holds no usable result market.
    """
    pages = _load_pages(payload)
    capture = _CaptureContext(
        source_url=source_url,
        captured_at=captured_at,
        raw_file=raw_file,
    )
    quotes = _collect_quotes(pages, capture)
    if not quotes:
        raise OlybetParseError(
            "No result-market quotes found. The provider may have changed its "
            "payload shape or be offering no supported markets."
        )
    return _deduplicate(quotes)


def _load_pages(payload: str) -> dict[str, dict[str, Any]]:
    """
    Read the captured payload into its component payloads per page route.

    Parameters
    ----------
    payload : str
        JSON text of the captured component payloads.

    Returns
    -------
    dict[str, dict[str, Any]]
        Component payloads keyed by page route.

    Raises
    ------
    OlybetParseError
        If the payload is not JSON or does not hold a ``pages`` mapping.
    """
    try:
        document = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise OlybetParseError(f"Capture is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise OlybetParseError("Capture must be a JSON object")
    pages = document.get(PAGES_KEY)
    if not isinstance(pages, dict):
        raise OlybetParseError(f"Capture must hold a '{PAGES_KEY}' mapping")
    return pages


def _collect_quotes(
    pages: dict[str, Any],
    capture: _CaptureContext,
) -> list[Quote]:
    """
    Build the quotes of every event of every captured page.

    Parameters
    ----------
    pages : dict[str, Any]
        Component payloads keyed by page route.
    capture : _CaptureContext
        Provenance of the capture.

    Returns
    -------
    list[Quote]
        Quotes in capture order.

    Note
    ----
    A coupon publishes one event in several sections, so the same document is
    collected twice and the duplicate quotes are removed after collection.
    """
    quotes: list[Quote] = []
    for page in pages.values():
        for event in _page_events(page):
            quotes.extend(_event_quotes(event, capture))
    return quotes


def _page_events(page: Any) -> list[dict[str, Any]]:
    """
    Read every event document held by one captured page.

    Parameters
    ----------
    page : Any
        Component payloads of one page route.

    Returns
    -------
    list[dict[str, Any]]
        Event documents in payload order.
    """
    if not isinstance(page, dict):
        return []
    events: list[dict[str, Any]] = []
    for payload in page.values():
        if isinstance(payload, dict):
            events.extend(_payload_events(payload))
    return events


def _payload_events(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Read the event documents of one component payload.

    Parameters
    ----------
    payload : dict[str, Any]
        Provider component payload.

    Returns
    -------
    list[dict[str, Any]]
        Event documents of the payload, whether it lists them directly or
        groups them into named sections, such as ``last_minutes``.
    """
    events = list(payload.get("events") or [])
    for section in payload.values():
        if isinstance(section, dict):
            events.extend(section.get("events") or [])
    return events


def _event_quotes(event: dict[str, Any], capture: _CaptureContext) -> list[Quote]:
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
        Quotes for the event's result markets, or an empty list when the event is
        not a pre-match head-to-head offering a fully priced result in a sport
        the project covers.

    Note
    ----
    Outright and boosted-price events name no participants, so they are skipped
    without being treated as malformed.
    """
    if not _is_prematch(event):
        return []
    participants = _participants(event)
    if participants is None:
        return []
    home_team, away_team = participants
    context = _event_context(event, home_team, away_team, capture)
    if not is_sport_of_interest(context.sport):
        return []
    markets = _result_selections(event, home_team, away_team)
    return [quote for selections in markets for quote in _market_quotes(selections, context)]


def _is_prematch(event: dict[str, Any]) -> bool:
    """
    Report whether an event is a pre-match event still open for betting.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event document.

    Returns
    -------
    bool
        True when the event is pre-match and not cancelled.
    """
    if event.get("state") != PREMATCH_STATE:
        return False
    return not event.get("is_canceled")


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
        Home and away participant names, as the provider types them, or None
        when the event is not a two-participant contest.
    """
    actors = event.get("actors") or []
    homes = _typed_labels(actors, "home")
    aways = _typed_labels(actors, "away")
    if len(homes) != 1 or len(aways) != 1:
        return None
    home_team, away_team = homes[0], aways[0]
    if not home_team or not away_team or home_team == away_team:
        return None
    return home_team, away_team


def _typed_labels(actors: list[dict[str, Any]], actor_type: str) -> list[str]:
    """
    Read the labels of the actors the provider types with one role.

    Parameters
    ----------
    actors : list[dict[str, Any]]
        Participant documents of one event.
    actor_type : str
        Provider role to keep, such as ``home`` or ``away``.

    Returns
    -------
    list[str]
        Non-empty labels of the actors carrying that role, in document order.
    """
    return [
        _clean_text(actor.get("label"))
        for actor in actors
        if _clean_text(actor.get("type")).lower() == actor_type
    ]


def _result_selections(
    event: dict[str, Any],
    home_team: str,
    away_team: str,
) -> list[list[dict[str, Any]]]:
    """
    Select the priced selections of an event's full-match result markets.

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
    list[list[dict[str, Any]]]
        Selections in provider order, at most one entry for the three-way result
        and one for the two-way result.

    Note
    ----
    When several markets with the same outcomes qualify, the lowest provider
    order wins, which is the plain result the coupon shows first.
    """
    candidates: list[tuple[int, list[dict[str, Any]]]] = []
    for market in event.get("markets") or []:
        selections = _market_selections(market, home_team, away_team)
        if selections is not None:
            candidates.append((_market_order(market), selections))
    candidates.sort(key=lambda candidate: candidate[0])
    by_outcomes: dict[int, list[dict[str, Any]]] = {}
    for _, selections in candidates:
        by_outcomes.setdefault(len(selections), selections)
    return list(by_outcomes.values())


def _market_order(market: dict[str, Any]) -> int:
    """
    Read the provider's own display order for a market.

    Parameters
    ----------
    market : dict[str, Any]
        One captured market document.

    Returns
    -------
    int
        The market order, or a large sentinel when the provider omits it, so an
        unordered market sorts last.
    """
    order = _as_int(market.get("order"))
    return 99 if order is None else order


def _market_selections(
    market: dict[str, Any],
    home_team: str,
    away_team: str,
) -> list[dict[str, Any]] | None:
    """
    Read a market's selections when it is a fully priced full-match result.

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
    list[dict[str, Any]] or None
        Selections in provider order, or None when the market is not a
        supported result market.
    """
    if market.get("selection_order_type") not in RESULT_MARKET_TYPES:
        return None
    bet = _result_bet(market)
    if bet is None:
        return None
    selections = _priced_selections(bet)
    if selections is None or not _names_result(selections, home_team, away_team):
        return None
    return selections


def _result_bet(market: dict[str, Any]) -> dict[str, Any] | None:
    """
    Read the single question a result market is published under.

    Parameters
    ----------
    market : dict[str, Any]
        One captured market document.

    Returns
    -------
    dict[str, Any] or None
        The market's only question, or None when the market groups several
        questions or asks something other than the plain full-match result.

    Note
    ----
    The provider labels its derived winner markets apart, so matching on the
    whole label keeps half-time, overtime, series, handicap, and draw-no-bet
    markets out without inspecting their selections.
    """
    bets = market.get("bets") or []
    if len(bets) != 1:
        return None
    bet = bets[0]
    if _clean_text(bet.get("label")) not in RESULT_MARKET_LABELS:
        return None
    return bet


def _priced_selections(bet: dict[str, Any]) -> list[dict[str, Any]] | None:
    """
    Read a question's selections when they are all priced.

    Parameters
    ----------
    bet : dict[str, Any]
        One captured question document.

    Returns
    -------
    list[dict[str, Any]] or None
        Selections in provider order, or None when the question is not a priced
        two-way or three-way market.

    Note
    ----
    One selection without a current price makes the whole market unusable
    rather than partial.
    """
    selections = bet.get("selections") or []
    if not MIN_OUTCOMES <= len(selections) <= MAX_OUTCOMES:
        return None
    if any(_price(selection) is None for selection in selections):
        return None
    return selections


def _names_result(
    selections: list[dict[str, Any]],
    home_team: str,
    away_team: str,
) -> bool:
    """
    Report whether selections name the two participants in result order.

    Parameters
    ----------
    selections : list[dict[str, Any]]
        Priced selections of one market, in provider order.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.

    Returns
    -------
    bool
        True when the first selection names the home participant, the last names
        the away participant, and a third selection is a draw.
    """
    labels = [_clean_text(selection.get("label")).lower() for selection in selections]
    if labels[0] != home_team.lower() or labels[-1] != away_team.lower():
        return False
    if len(selections) == MAX_OUTCOMES:
        return labels[1] in DRAW_LABELS
    return True


def _price(selection: dict[str, Any]) -> Decimal | None:
    """
    Read the current decimal price of one selection.

    Parameters
    ----------
    selection : dict[str, Any]
        One captured selection document.

    Returns
    -------
    Decimal or None
        The current decimal price, or None when it is absent or not a usable
        decimal above one.
    """
    raw = selection.get("odds")
    if raw is None:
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
    home_team: str,
    away_team: str,
    capture: _CaptureContext,
) -> _EventContext:
    """
    Build the metadata shared by every quote of one event.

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
        Metadata common to every quote of the event.
    """
    sport = event.get("sport") or {}
    return _EventContext(
        sport=resolve_sport(sport.get("id"), sport.get("label") or ""),
        competition=_competition(event),
        event_name=f"{home_team} v {away_team}",
        home_team=home_team,
        away_team=away_team,
        date_label=_date_label(event),
        time_label=_time_label(event),
        source_url=capture.source_url,
        captured_at=capture.captured_at,
        raw_file=capture.raw_file,
        event_url=event_page_url(capture.source_url, event.get("url")),
    )


def _market_quotes(
    selections: list[dict[str, Any]],
    context: _EventContext,
) -> list[Quote]:
    """
    Build the quotes of a three-way or two-way result market.

    Parameters
    ----------
    selections : list[dict[str, Any]]
        Priced selections of the result market, in provider order.
    context : _EventContext
        Metadata common to every quote of the event.

    Returns
    -------
    list[Quote]
        One quote per selection, in provider order.
    """
    labels = _result_labels(len(selections))
    quotes: list[Quote] = []
    for (selection, fixed_name), item in zip(labels, selections, strict=True):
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
                market=_market_name(len(selections)),
                selection=selection,
                selection_name=fixed_name or _clean_text(item.get("label")),
                odds_decimal=_price(item),
                in_play=False,
                source_url=context.source_url,
                captured_at=context.captured_at,
                raw_file=context.raw_file,
                event_url=context.event_url,
            )
        )
    return quotes


def _result_labels(outcome_count: int) -> tuple[tuple[str, str | None], ...]:
    """
    Return the selection identifiers a result market emits.

    Parameters
    ----------
    outcome_count : int
        Number of priced selections in the market.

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
        Number of priced selections in the market.

    Returns
    -------
    str
        The two-way or three-way market identifier.
    """
    return MARKET_1X2 if outcome_count == MAX_OUTCOMES else MARKET_MONEYLINE


def _competition(event: dict[str, Any]) -> str:
    """
    Build the competition name from an event's country and competition.

    Parameters
    ----------
    event : dict[str, Any]
        One captured event document.

    Returns
    -------
    str
        Country and competition joined, with a repeated label kept once because
        international competitions carry the same name at both levels.
    """
    labels = [
        _clean_text((event.get("category") or {}).get("label")),
        _clean_text((event.get("competition") or {}).get("label")),
    ]
    unique: list[str] = []
    for label in labels:
        if label and label not in unique:
            unique.append(label)
    return COMPETITION_SEPARATOR.join(unique)


def _event_local_time(event: dict[str, Any]) -> datetime | None:
    """
    Convert an event's kickoff to the provider's local timezone.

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
    return moment.astimezone(ZoneInfo(EVENT_TIMEZONE))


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
        Label such as ``18:30``, or None when no kickoff is available.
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
    OlybetError
        If the parser rejects the capture.
    """
    try:
        quotes = parser(
            payload,
            source_url=source_url,
            captured_at=captured_at,
            raw_file=raw_file,
        )
    except OlybetParseError as exc:
        suffix = f" {error_hint}" if error_hint else ""
        raise OlybetError(f"{exc}{suffix}") from exc
    quotes_path = append_quotes(data_dir, quotes, captured_at, output_format)
    return quotes, quotes_path

