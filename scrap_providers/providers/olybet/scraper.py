"""Read-only Playwright capture of OlyBet's public pre-match coupons.

OlyBet runs on Sportradar's Sportnco platform, a server-rendered Vue application
whose every route is drawn from one component document that the app requests
from the platform's own data-tree endpoint. The capture therefore reproduces the
app's own data requests, one per route, and records the event payloads the app
receives: no request parameters are invented, they are the ones the app sends
for the route itself.

Every coupon the platform publishes is reachable the same way: the sport menu
lists the sport routes and, below each sport, its competition routes. A sport
coupon only features a handful of events, so the capture also visits every
competition that prices matches, whose coupon lists all of its pre-match events.
Routes are captured in menu order, and a route that answers with nothing is
skipped so the rest of the coupon is still recorded. Requests stay sequential
and spaced out, because the endpoint rejects a burst of requests from the same
client, and the walk stops once the endpoint keeps refusing. A route is only
left out when the menu's own totals show it has nothing to add: a competition
whose every event and bet an earlier coupon already returned, or the coupon of
an outright sport that prices no competition worth visiting.

Capturing stops at the JSON checkpoint: the merged payload is written verbatim
and parsing, plus storage, are a later step that reads the file this module
returns.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, NamedTuple
from urllib.parse import urlsplit

from playwright.sync_api import BrowserContext, Page
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from ...common_functions.browser import IMAGE_FREE_ARGUMENTS
from ...common_functions.constants import DEFAULT_TIMEOUT_MS, USER_AGENT
from .errors import OlybetError
from .storage import save_raw_json

# What: OlyBet public sportsbook entry page.
# Use case: Default navigation target for live captures; the sport routes the
# capture visits are discovered from the menu this page's data carries.
# Format: Absolute HTTPS URL.
DEFAULT_URL = "https://apuestas.olybet.es/es"

# What: Platform endpoint that serves one component document per route.
# Business rule: Only this endpoint publishes the event documents the parser
# reads, so no other traffic is retained.
# Format: Absolute HTTPS URL.
DATA_TREE_URL = "https://ws.olybet.es/component/datatree"

# What: Route prefix of a sport coupon.
# Business rule: The sport menu links sport coupons through this prefix, and
# only those routes are visited as sports.
# Format: Absolute path fragment.
SPORT_ROUTE_PREFIX = "/es/deporte/"

# What: Route prefix of a competition coupon.
# Business rule: The sport menu nests competitions through this prefix, and a
# competition coupon lists every event a sport coupon only samples.
# Format: Absolute path fragment.
COMPETITION_ROUTE_PREFIX = "/es/competicion/"

# What: Sport ids whose competitions never price a two-participant result.
# Business rule: Boosted prices, motorsport, cycling, golf, biathlon, and alpine
# skiing only sell outrights, so their competitions are not requested.
# Format: Frozenset of integer provider sport ids.
OUTRIGHT_SPORT_IDS = frozenset({16, 18, 19, 22, 63, 71})

# What: Smallest number of bets a competition must price to be visited.
# Business rule: A competition pricing a single bet only sells its outright
# winner, so requesting it would spend a throttled request on no match.
# Units: Count of priced bets.
MIN_COMPETITION_BETS = 2

# What: Component holding the sport menu of the application shell.
# Business rule: Every route carries the shell, so the sport routes are read
# from it rather than from rendered markup.
# Format: Lowercase component key.
SPORT_MENU_COMPONENT = "menu_sport"

# What: Component holding a sport page's featured event sections.
# Business rule: This is the sport coupon the page shows, and it carries the
# markets of every event it lists.
# Format: Lowercase component key.
FEATURED_COMPONENT = "sport_page_featured"

# What: Component holding every pre-match event of a competition page.
# Business rule: This is the competition's whole coupon, and it carries the
# markets of every event it lists.
# Format: Lowercase component key.
COMPETITION_COMPONENT = "prematch_event_list"

# What: Capture key holding the component payloads, grouped by route.
# Business rule: The parser reads this key, and grouping by route preserves the
# page each payload was captured from.
# Format: Lowercase object key.
PAGES_KEY = "pages"

# What: Request context the application sends with every route request.
# Business rule: The endpoint validates the device, language, and timezone the
# app declares, so the capture repeats the app's own values verbatim.
# Format: Dict of provider context fields; ``url_key`` is added per route.
REQUEST_CONTEXT = {
    "version": "1.0.1",
    "device": "web_vuejs_desktop",
    "lang": "es",
    "timezone": "Europe/Madrid",
    "url_params": {},
}

# What: Request headers the application sends with every route request.
# Business rule: The endpoint answers JSON only to the app's own content type
# and declared language.
# Format: Dict of HTTP header name to value.
REQUEST_HEADERS = {"content-type": "application/json", "accept-language": "es-ES"}

# What: In-page script that posts one route request and returns its response.
# Business rule: The request must run in the page's own session so it carries
# the cookies the endpoint expects, exactly as the app's own requests do.
# Format: JavaScript arrow function taking ``[url, context, headers]``.
DATA_TREE_SCRIPT = """
async ([url, context, headers]) => {
  try {
    const response = await fetch(url, {
      method: "POST",
      headers: headers,
      body: JSON.stringify({ context: context }),
    });
    return { status: response.status, text: await response.text() };
  } catch (error) {
    return { status: 0, text: String(error) };
  }
}
"""

# What: Locale and timezone asked of the captured browser.
# Business rule: Event labels and kickoff times must match the Spanish market
# the quotes describe.
# Format: Dict of Playwright browser-context options.
CAPTURE_CONTEXT_SETTINGS = {"locale": "es-ES", "timezone_id": "Europe/Madrid"}

# What: Viewport asked of the captured browser.
# Business rule: The application renders its full sport menu only at a desktop
# width.
# Format: Dict with the pixel width and height of the page.
COUPON_VIEWPORT = {"width": 1440, "height": 1200}

# What: Settling time after the entry page opens.
# Business rule: The application establishes its session and shell before the
# route requests are answered, so the capture waits once instead of polling.
# Units: Milliseconds.
LANDING_SETTLE_MS = 9_000

# What: Pause between route requests.
# Business rule: The endpoint rejects a burst of route requests, so the capture
# spaces them out generously instead of firing them back to back.
# Units: Milliseconds.
REQUEST_INTERVAL_MS = 900

# What: Attempts made for one route request.
# Business rule: A throttled request can fail once and still answer on a retry,
# so a route is not lost to a transient rejection.
# Format: Positive integer attempt count.
REQUEST_ATTEMPTS = 2

# What: Pause before retrying a route request that failed.
# Business rule: The throttling window closes shortly after the rejection.
# Units: Milliseconds.
RETRY_SETTLE_MS = 1_500

# What: Consecutive refused routes that end the walk.
# Business rule: A run of refusals means the endpoint is blocking the client, so
# the capture stops and keeps what it has instead of insisting.
# Units: Count of consecutive routes.
REFUSED_ROUTES_LIMIT = 5


# What: Event state marking a pre-match event.
# Business rule: Only pre-match events reach the quotes, so an event in play
# never counts towards a competition being complete.
# Format: Lowercase provider state code.
PREMATCH_STATE = "pm"

# What: Bets held per event, grouped by competition id.
# Use case: Tells whether a competition's whole coupon was already returned.
# Format: Dict of competition id to a dict of event id to its count of bets.
HeldBets = dict[Any, dict[Any, int]]


class OlybetScrapeError(OlybetError):
    """A live capture failed or returned no trustworthy payload."""


class _CompetitionTotals(NamedTuple):
    """
    Size of one competition's coupon, as the menu states it.

    Parameters
    ----------
    competition_id : Any
        Provider competition id, shared with the competition's events.
    events : int
        Number of events the competition offers.
    bets : int
        Number of bets those events price in total.
    """

    competition_id: Any
    events: int
    bets: int


def scrape_olybet(
    *,
    data_dir: Path,
    headless: bool = True,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str = DEFAULT_URL,
) -> tuple[Path, str]:
    """
    Capture public OlyBet sport and competition coupons and save the payload.

    Parameters
    ----------
    data_dir : Path
        Root directory for raw captures.
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        OlyBet sportsbook URL to discover the sport menu from.

    Returns
    -------
    tuple[Path, str]
        Saved raw payload path and the URL the capture started from.

    Raises
    ------
    OlybetScrapeError
        If the sportsbook cannot be opened or no route yields an event payload.

    Note
    ----
    The capture stops at the payload checkpoint. Parsing and storage are a later
    step that reads the returned file.
    """
    captured_at = datetime.now(timezone.utc)
    payload = _capture_payload(headless=headless, timeout_ms=timeout_ms, url=url)
    raw_path = save_raw_json(data_dir, payload, captured_at)
    return raw_path, url


def _capture_payload(*, headless: bool, timeout_ms: int, url: str) -> str:
    """
    Render every public coupon route and merge the payloads it returns.

    Parameters
    ----------
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        OlyBet sportsbook URL to discover the sport menu from.

    Returns
    -------
    str
        Merged JSON payload holding each route's captured component payloads.

    Raises
    ------
    OlybetScrapeError
        If the entry page cannot be opened or no route returns events.
    """
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless, args=IMAGE_FREE_ARGUMENTS)
        try:
            context = browser.new_context(
                user_agent=USER_AGENT,
                viewport=COUPON_VIEWPORT,
                **CAPTURE_CONTEXT_SETTINGS,
            )
            return _capture_pages(context, url, timeout_ms)
        finally:
            browser.close()


def _capture_pages(context: BrowserContext, url: str, timeout_ms: int) -> str:
    """
    Visit every discoverable coupon route and collect its event payloads.

    Parameters
    ----------
    context : BrowserContext
        Browser context the capture page is created in.
    url : str
        OlyBet sportsbook URL to discover the sport menu from.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    str
        Merged JSON payload holding each route's captured component payloads.

    Raises
    ------
    OlybetScrapeError
        If the entry page cannot be read or no sport coupon returns events.
    """
    page = context.new_page()
    page.set_default_timeout(timeout_ms)
    try:
        _open_entry(page, url, timeout_ms)
        entry = _request_document(page, _url_key(url))
        if entry is None:
            raise OlybetScrapeError(f"Could not read the OlyBet data tree for {url}")
        pages = _coupon_pages(page, _coupon_routes(entry), _competition_totals(entry))
    finally:
        page.close()
    if not pages:
        raise OlybetScrapeError("No sport coupon returned an event payload")
    return json.dumps({PAGES_KEY: pages}, ensure_ascii=False)


def _open_entry(page: Page, url: str, timeout_ms: int) -> None:
    """
    Open the sportsbook entry page and let its shell render.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    url : str
        OlyBet sportsbook URL to open.
    timeout_ms : int
        Maximum wait in milliseconds for navigation.

    Raises
    ------
    OlybetScrapeError
        If the entry page cannot be opened.
    """
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    except PlaywrightError as exc:
        raise OlybetScrapeError(f"Could not open the OlyBet sportsbook {url}: {exc}") from exc
    page.wait_for_timeout(LANDING_SETTLE_MS)


def _coupon_routes(entry: dict[str, Any]) -> list[tuple[str, str]]:
    """
    List every coupon route the application's own menu publishes.

    Parameters
    ----------
    entry : dict[str, Any]
        Component document of the entry route.

    Returns
    -------
    list[tuple[str, str]]
        Route and the component holding its events, sports before competitions.
    """
    sports = [(key, FEATURED_COMPONENT) for key in _sport_keys(entry)]
    competitions = [(key, COMPETITION_COMPONENT) for key in _competition_keys(entry)]
    return sports + competitions


def _coupon_pages(
    page: Page,
    routes: list[tuple[str, str]],
    totals: dict[str, _CompetitionTotals],
) -> dict[str, dict[str, Any]]:
    """
    Capture every coupon the application's own menu lists.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    routes : list[tuple[str, str]]
        Coupon routes, each with the component holding its events.
    totals : dict[str, _CompetitionTotals]
        Menu totals keyed by competition route.

    Returns
    -------
    dict[str, dict[str, Any]]
        Component payloads keyed by the route they were captured from.

    Note
    ----
    A coupon can be unavailable or price nothing at all; it is skipped so the
    remaining coupons are still captured, unless the endpoint refuses several in
    a row. A competition already held in full is not requested again.
    """
    pages: dict[str, dict[str, Any]] = {}
    held: HeldBets = defaultdict(dict)
    refused = 0
    for route, component_key in routes:
        if _is_held(totals.get(route), held):
            continue
        document = _request_document(page, route)
        if document is not None:
            refused = 0
            captured = _page_payload(document, component_key)
            pages.update(captured)
            _record_held_bets(captured, held)
            continue
        refused += 1
        if refused >= REFUSED_ROUTES_LIMIT:
            break
    return pages


def _is_held(totals: _CompetitionTotals | None, held: HeldBets) -> bool:
    """
    Report whether earlier coupons already returned a whole competition.

    Parameters
    ----------
    totals : _CompetitionTotals or None
        Menu totals of the competition, or None when the menu states none.
    held : HeldBets
        Bets held per event so far.

    Returns
    -------
    bool
        True when every event and every bet the menu counts is already held.

    Note
    ----
    Sport coupons shorten the market list of a widely traded event, so holding
    its events is not enough: the bets must add up too.
    """
    if totals is None or not totals.events or not totals.bets:
        return False
    events = held.get(totals.competition_id) or {}
    return len(events) >= totals.events and sum(events.values()) >= totals.bets


def _record_held_bets(captured: dict[str, dict[str, Any]], held: HeldBets) -> None:
    """
    Count the bets of every pre-match event a coupon returned.

    Parameters
    ----------
    captured : dict[str, dict[str, Any]]
        Component payloads of one route, keyed by that route.
    held : HeldBets
        Bets held per event so far; updated in place.
    """
    for components in captured.values():
        for payload in components.values():
            for event in _payload_events(payload):
                if event.get("state") != PREMATCH_STATE:
                    continue
                competition_id = (event.get("competition") or {}).get("id")
                bets = sum(len(market.get("bets") or []) for market in event.get("markets") or [])
                held[competition_id][event.get("id")] = bets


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
        Event documents, whether listed directly or grouped into sections.
    """
    events = list(payload.get("events") or [])
    for section in payload.values():
        if isinstance(section, dict):
            events.extend(section.get("events") or [])
    return events


def _request_document(page: Page, url_key: str) -> dict[str, Any] | None:
    """
    Read one route's component document from the platform endpoint.

    Parameters
    ----------
    page : Page
        Page whose session the request runs in.
    url_key : str
        Route to request, as the application addresses it.

    Returns
    -------
    dict[str, Any] or None
        The route's component document, or None when every attempt failed.

    Note
    ----
    The request is spaced out and retried once, because the endpoint throttles a
    burst of route requests.
    """
    for _attempt in range(REQUEST_ATTEMPTS):
        page.wait_for_timeout(REQUEST_INTERVAL_MS)
        result = page.evaluate(
            DATA_TREE_SCRIPT,
            [DATA_TREE_URL, _request_context(url_key), REQUEST_HEADERS],
        )
        document = _decode_response(result)
        if document is not None:
            return document
        page.wait_for_timeout(RETRY_SETTLE_MS)
    return None


def _request_context(url_key: str) -> dict[str, Any]:
    """
    Build the request context of one route.

    Parameters
    ----------
    url_key : str
        Route to request, as the application addresses it.

    Returns
    -------
    dict[str, Any]
        The application's own context fields for that route.
    """
    return {**REQUEST_CONTEXT, "url_key": url_key}


def _decode_response(result: Any) -> dict[str, Any] | None:
    """
    Decode one route response into its component document.

    Parameters
    ----------
    result : Any
        Value the in-page request script returned.

    Returns
    -------
    dict[str, Any] or None
        The decoded document, or None when the response failed or is not a JSON
        object.
    """
    if not isinstance(result, dict) or result.get("status") != 200:
        return None
    try:
        document = json.loads(result.get("text") or "")
    except json.JSONDecodeError:
        return None
    return document if isinstance(document, dict) else None


def _page_payload(
    document: dict[str, Any],
    component_key: str,
) -> dict[str, dict[str, Any]]:
    """
    Key one route's component payload by the route it belongs to.

    Parameters
    ----------
    document : dict[str, Any]
        Component document of one route.
    component_key : str
        Component whose payload should be retained.

    Returns
    -------
    dict[str, dict[str, Any]]
        The payload under the route key, or an empty mapping when the route does
        not publish that component.
    """
    payload = _find_component(document, component_key)
    if payload is None:
        return {}
    return {str(document.get("url_key") or ""): {component_key: payload}}


def _find_component(document: dict[str, Any], component_key: str) -> dict[str, Any] | None:
    """
    Read one component payload from a route's component tree.

    Parameters
    ----------
    document : dict[str, Any]
        Component document of one route.
    component_key : str
        Component to read.

    Returns
    -------
    dict[str, Any] or None
        The component's payload, or None when the tree does not carry it.
    """
    for node in _walk_tree(document.get("tree") or {}):
        if node.get("tree_compo_key") == component_key:
            payload = node.get("data")
            return payload if isinstance(payload, dict) else None
    return None


def _walk_tree(node: Any) -> Iterator[dict[str, Any]]:
    """
    Walk a route's component tree in document order.

    Parameters
    ----------
    node : Any
        Tree node to start from.

    Returns
    -------
    Iterator[dict[str, Any]]
        Every node of the tree, parents before their children.
    """
    if not isinstance(node, dict):
        return
    yield node
    for child in node.get("components") or []:
        yield from _walk_tree(child)


def _sport_keys(document: dict[str, Any]) -> list[str]:
    """
    Read the sport routes of the application's own sport menu.

    Parameters
    ----------
    document : dict[str, Any]
        Component document of the entry route.

    Returns
    -------
    list[str]
        Sport routes in menu order, without duplicates and without the outright
        sports that have nothing to add.
    """
    payload = _find_component(document, SPORT_MENU_COMPONENT)
    if payload is None:
        return []
    keys: list[str] = []
    for item in _menu_items(payload.get("menu") or []):
        url = _clean_url(item.get("url"))
        if not url.startswith(SPORT_ROUTE_PREFIX) or url in keys:
            continue
        if not _sells_only_winners(item):
            keys.append(url)
    return keys


def _sells_only_winners(sport: dict[str, Any]) -> bool:
    """
    Report whether a sport's coupon can only list outright winners.

    Parameters
    ----------
    sport : dict[str, Any]
        Menu entry of the sport, with the competitions nested below it.

    Returns
    -------
    bool
        True when an outright sport lists its competitions and none of them
        prices more than a single bet.

    Note
    ----
    An outright sport whose competition prices several bets may be selling
    head-to-heads, such as golf's team events, so its coupon is still visited.
    """
    nested = list(_nested_items(sport.get("menu") or []))
    if sport.get("id") not in OUTRIGHT_SPORT_IDS or not nested:
        return False
    return not any(_prices_matches(item, _clean_url(item.get("url"))) for item in nested)


def _competition_keys(document: dict[str, Any]) -> list[str]:
    """
    Read the competition routes nested below the menu's sports.

    Parameters
    ----------
    document : dict[str, Any]
        Component document of the entry route.

    Returns
    -------
    list[str]
        Routes of the competitions pricing matches, in menu order, without
        duplicates.
    """
    payload = _find_component(document, SPORT_MENU_COMPONENT) or {}
    sports = [
        sport
        for sport in payload.get("menu") or []
        if sport.get("id") not in OUTRIGHT_SPORT_IDS
    ]
    routes = [
        (item, _clean_url(item.get("url")))
        for item in _nested_items(sports)
    ]
    return list(dict.fromkeys(url for item, url in routes if _prices_matches(item, url)))


def _competition_totals(document: dict[str, Any]) -> dict[str, _CompetitionTotals]:
    """
    Read how many events and bets the menu counts in each competition.

    Parameters
    ----------
    document : dict[str, Any]
        Component document of the entry route.

    Returns
    -------
    dict[str, _CompetitionTotals]
        Menu totals keyed by competition route.
    """
    payload = _find_component(document, SPORT_MENU_COMPONENT) or {}
    totals: dict[str, _CompetitionTotals] = {}
    for item in _nested_items(payload.get("menu") or []):
        url = _clean_url(item.get("url"))
        if url.startswith(COMPETITION_ROUTE_PREFIX):
            totals.setdefault(
                url,
                _CompetitionTotals(item.get("id"), item.get("nb_events") or 0, item.get("nb_bets") or 0),
            )
    return totals


def _prices_matches(item: dict[str, Any], url: str) -> bool:
    """
    Report whether a menu entry is a competition worth requesting.

    Parameters
    ----------
    item : dict[str, Any]
        Menu entry as the application publishes it.
    url : str
        Bare route of the entry.

    Returns
    -------
    bool
        True when the entry is a competition pricing more than an outright.
    """
    return (
        url.startswith(COMPETITION_ROUTE_PREFIX)
        and (item.get("nb_bets") or 0) >= MIN_COMPETITION_BETS
    )


def _nested_items(menu: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """
    Walk menu entries at every depth.

    Parameters
    ----------
    menu : list[dict[str, Any]]
        Menu entries as the application publishes them.

    Returns
    -------
    Iterator[dict[str, Any]]
        Every entry, parents before their children.
    """
    for entry in menu:
        yield entry
        yield from _nested_items(entry.get("menu") or [])


def _menu_items(menu: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Flatten the sport menu into its entries and their children.

    Parameters
    ----------
    menu : list[dict[str, Any]]
        Menu entries as the application publishes them.

    Returns
    -------
    list[dict[str, Any]]
        Entries followed by the children each entry nests, in menu order.

    Note
    ----
    The menu nests the most traded sports under a "live now" entry, so a sport
    coupon would be missed by reading the top level alone.
    """
    items: list[dict[str, Any]] = []
    for entry in menu:
        items.append(entry)
        items.extend(entry.get("menu") or [])
    return items


def _clean_url(value: Any) -> str:
    """
    Normalize a provider route into its bare path.

    Parameters
    ----------
    value : Any
        Route taken from a provider link.

    Returns
    -------
    str
        Trimmed path with surrounding whitespace and any trailing slash removed,
        or an empty string when the link carries no route.
    """
    if not isinstance(value, str):
        return ""
    return value.strip().rstrip("/")


def _url_key(url: str) -> str:
    """
    Read the route key the application uses for a URL.

    Parameters
    ----------
    url : str
        Absolute URL to read the route from.

    Returns
    -------
    str
        The URL path without a trailing slash, or ``/`` when the URL has none.
    """
    return urlsplit(url).path.rstrip("/") or "/"

