"""Read-only Playwright capture of Betfair's public pre-match coupons.

Betfair.es refuses plain HTTP clients and serves its sportsbook as a
single-page application whose coupons arrive as card documents from the
provider's own GraphQL endpoint. The capture therefore drives the rendered
page and records the documents the app itself requests, rather than composing
requests.

A coupon opens on the market the provider recommends, which for football is a
result variant carrying a two-goal advantage rather than the plain result, so
the capture asks the coupon's own market switcher for a plain result market
before it records anything. Capturing stops at the card checkpoint: the merged
card documents are written verbatim, and parsing plus storage are a later step
that reads the file this module returns.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from playwright.sync_api import BrowserContext, Locator, Page
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from ...common_functions.constants import DEFAULT_TIMEOUT_MS, USER_AGENT
from .errors import BetfairError
from .storage import save_raw_json

# What: Origin every Betfair coupon route is built from.
# Business rule: The sport coupons are addressed by absolute route, so the
# origin is kept once instead of being repeated in every route.
# Format: Absolute HTTPS origin without a trailing slash.
BASE_URL = "https://www.betfair.es"

# What: Route of the football coupon.
# Business rule: Football is the provider's largest coupon and the default
# navigation target of a capture.
# Format: Absolute path below the origin.
FOOTBALL_PATH = "/sport/football"

# What: Sport coupons visited by one capture, in visit order.
# Business rule: The provider publishes each sport on its own coupon route, and
# every route listed here was verified to publish priced result markets; sports
# whose coupons carry no priced result are deliberately absent.
# Format: Tuple of absolute paths below the origin.
COUPON_PATHS = (
    FOOTBALL_PATH,
    "/sport/badminton",
    "/sport/futsal",
    "/sport/esports",
    "/sport/basketball",
    "/sport/tennis",
    "/sport/rugby-union",
    "/sport/cricket",
    "/sport/boxing",
    "/sport/american-football",
    "/sport/volleyball",
    "/sport/table-tennis",
)

# What: Betfair's public pre-match football coupon.
# Use case: Default navigation target for captures; the remaining coupons are
# derived from it.
# Format: Absolute HTTPS URL.
DEFAULT_URL = f"{BASE_URL}{FOOTBALL_PATH}"

# What: Locale and timezone asked of the captured browser.
# Business rule: Market names, language, and kickoff labels must match the
# Spanish market the quotes describe.
# Format: Dict of Playwright browser-context options.
CAPTURE_CONTEXT_SETTINGS = {"locale": "es-ES", "timezone_id": "Europe/Madrid"}

# What: Viewport asked of the captured browser.
# Business rule: A coupon only requests the cards that fit its viewport, so the
# page is rendered tall enough for a whole coupon to be priced in one visit.
# Format: Dict with the pixel width and height of the page.
COUPON_VIEWPORT = {"width": 1600, "height": 4000}

# What: Cookie-notice button the capture accepts before touching the coupon.
# Business rule: The notice covers the coupon and swallows pointer events, so
# the page is unusable until the notice is answered.
# Format: CSS selector of the accept button.
CONSENT_BUTTON_SELECTOR = "#onetrust-accept-btn-handler"

# What: Elements of the cookie notice removed when no accept button is present.
# Business rule: A published page must stay comparable even when the notice
# renders without its buttons.
# Format: CSS selector of the notice and its click-blocking overlay.
CONSENT_OVERLAY_SELECTOR = "#onetrust-consent-sdk, .onetrust-pc-dark-filter"

# What: Script removing the cookie notice overlay from the page.
# Business rule: Keeps the coupon clickable when the notice offers no button.
# Format: JavaScript expression evaluated in the page.
REMOVE_CONSENT_SCRIPT = (
    f"() => document.querySelectorAll('{CONSENT_OVERLAY_SELECTOR}')"
    ".forEach(node => node.remove())"
)

# What: Button opening a coupon's market switcher.
# Business rule: The switcher is how the app itself changes the market a coupon
# displays, so it is the only supported way to reach the plain result market.
# Format: CSS selector.
SWITCHER_BUTTON_SELECTOR = "button[class*=marketSwitcher]"

# What: Options of the market switcher selecting a plain match result.
# Business rule: The provider labels its other result markets with a goal
# advantage, so only the plain market types the parser accepts may be asked for;
# the first option that exists is the sport's own plain result market.
# Format: Tuple of CSS selectors of the options' radio inputs.
RESULT_OPTION_SELECTORS = (
    "input[id='ppb:marketType:MATCH_ODDS']",
    "input[id='ppb:marketType:MONEY_LINE']",
)

# What: URL fragment of the endpoint publishing the coupon card documents.
# Business rule: Only this endpoint carries market prices, so no other traffic
# is retained.
# Format: Absolute path fragment.
CARDS_PATH_MARKER = "bff-gql"

# What: Settling time after a coupon page opens.
# Business rule: The app renders its shell first and requests its cards after,
# so the capture waits before it touches the page.
# Units: Milliseconds.
PAGE_SETTLE_MS = 12_000

# What: Settling time after the market switcher is answered.
# Business rule: Changing the market makes the app re-request every visible
# card, so the capture waits once rather than polling.
# Units: Milliseconds.
COUPON_SETTLE_MS = 12_000

# What: Settling time around a switcher interaction.
# Business rule: The switcher opens and its option reacts over a short
# animation that must finish before the next click.
# Units: Milliseconds.
SWITCHER_SETTLE_MS = 2_500

# What: Settling time after the cookie notice is accepted.
# Business rule: Prices continue to render while the notice animates away.
# Units: Milliseconds.
CONSENT_SETTLE_MS = 2_500

# What: Timeout of one switcher interaction.
# Business rule: The switcher is small and either reacts quickly or not at all,
# so it is not given the full navigation budget.
# Units: Milliseconds.
SWITCHER_TIMEOUT_MS = 15_000

# What: JSON key holding the captured coupons.
# Business rule: The parser reads this key, and keeping one entry per coupon
# preserves the sport each card document was captured for.
# Format: Lowercase object key.
COUPONS_KEY = "coupons"

# What: JSON key holding the URL of one captured coupon.
# Business rule: Records which sport route a group of cards came from.
# Format: Lowercase object key.
COUPON_URL_KEY = "url"

# What: JSON key holding the card documents of one captured coupon.
# Business rule: The parser reads this key for the market documents of a sport.
# Format: Lowercase object key.
CARDS_KEY = "cards"

# What: Type name of the coupon card document carrying a market and its prices.
# Business rule: The published cards also include headers and swimlanes, which
# carry no prices and are dropped at capture time.
# Format: GraphQL type name.
EVENT_CARD_TYPE = "EventMarketCard"

# What: Name of the response field holding the card documents of a request.
# Business rule: Every coupon response publishes its cards under this field.
# Format: Response field name.
CARDS_FIELD = "Cards"


class BetfairScrapeError(BetfairError):
    """A live capture failed or returned no trustworthy payload."""


def scrape_betfair(
    *,
    data_dir: Path,
    headless: bool = True,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str = DEFAULT_URL,
) -> tuple[Path, str]:
    """
    Capture public Betfair sport coupons and save the raw card payload.

    Parameters
    ----------
    data_dir : Path
        Root directory for raw captures.
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        Betfair coupon URL to capture first.

    Returns
    -------
    tuple[Path, str]
        Saved raw payload path and the URL the capture started from.

    Raises
    ------
    BetfairScrapeError
        If the coupon cannot be opened or no coupon publishes a card.

    Note
    ----
    The capture stops at the card checkpoint. Parsing and storage are a later
    step that reads the returned file.
    """
    captured_at = datetime.now(timezone.utc)
    payload = _capture_payload(headless=headless, timeout_ms=timeout_ms, url=url)
    raw_path = save_raw_json(data_dir, payload, captured_at)
    return raw_path, url


def _capture_payload(*, headless: bool, timeout_ms: int, url: str) -> str:
    """
    Render every public sport coupon and merge the cards they publish.

    Parameters
    ----------
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        Betfair coupon URL to capture first.

    Returns
    -------
    str
        JSON payload holding one entry per captured coupon.

    Raises
    ------
    BetfairScrapeError
        If no coupon returns a card document.
    """
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless)
        try:
            context = browser.new_context(
                user_agent=USER_AGENT,
                viewport=COUPON_VIEWPORT,
                **CAPTURE_CONTEXT_SETTINGS,
            )
            coupons = _captured_coupons(context, _coupon_urls(url), timeout_ms)
        finally:
            browser.close()
    if not coupons:
        raise BetfairScrapeError("No Betfair coupon published a card document")
    return json.dumps({COUPONS_KEY: coupons}, ensure_ascii=False)


def _coupon_urls(url: str) -> list[str]:
    """
    List the coupon URLs one capture visits.

    Parameters
    ----------
    url : str
        Coupon URL the caller asked for.

    Returns
    -------
    list[str]
        The requested URL followed by every other known coupon URL, in visit
        order and without duplicates.
    """
    urls = [url]
    urls.extend(f"{BASE_URL}{path}" for path in COUPON_PATHS)
    return list(dict.fromkeys(urls))


def _captured_coupons(
    context: BrowserContext,
    urls: list[str],
    timeout_ms: int,
) -> list[dict[str, Any]]:
    """
    Capture the cards every coupon URL publishes.

    Parameters
    ----------
    context : BrowserContext
        Browser context the capture pages are created in.
    urls : list[str]
        Coupon URLs to visit.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    list[dict[str, Any]]
        One entry per coupon that published a card, holding the coupon URL and
        its captured card documents.

    Note
    ----
    A route can be unavailable, time out, or offer no priced card; that coupon
    is skipped so the remaining sports are still captured.
    """
    coupons: list[dict[str, Any]] = []
    for coupon_url in urls:
        try:
            cards = _coupon_cards(context, coupon_url, timeout_ms)
        except PlaywrightError:
            continue
        if cards:
            coupons.append({COUPON_URL_KEY: coupon_url, CARDS_KEY: cards})
    return coupons


def _coupon_cards(context: BrowserContext, url: str, timeout_ms: int) -> list[dict]:
    """
    Capture the card documents one coupon publishes.

    Parameters
    ----------
    context : BrowserContext
        Browser context the capture page is created in.
    url : str
        Coupon URL to open.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    list[dict]
        Captured card documents, or an empty list when the coupon requests no
        card or returns a payload that cannot be read.

    Raises
    ------
    playwright.sync_api.Error
        If the coupon cannot be opened within the timeout.
    """
    page = context.new_page()
    held: list[str] = []
    listener = _record_card_payload(held)
    page.on("response", listener)
    try:
        _visit_coupon(page, url, timeout_ms)
        _request_result_market(page)
    finally:
        page.remove_listener("response", listener)
        page.close()
    return _merge_cards(held)


def _visit_coupon(page: Page, url: str, timeout_ms: int) -> None:
    """
    Open a coupon and let its shell render.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    url : str
        Coupon URL to open.
    timeout_ms : int
        Maximum wait in milliseconds for navigation.
    """
    page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    page.wait_for_timeout(PAGE_SETTLE_MS)


def _request_result_market(page: Page) -> None:
    """
    Bring a rendered coupon to its plain match-result market.

    Parameters
    ----------
    page : Page
        Page holding the rendered coupon.

    Note
    ----
    Prices only render once the cookie notice is answered and the coupon has
    re-requested its cards for the answer the market switcher received.
    """
    _settle_consent(page)
    _select_result_market(page)
    page.wait_for_timeout(COUPON_SETTLE_MS)


def _settle_consent(page: Page) -> None:
    """
    Answer the cookie notice so the coupon becomes clickable.

    Parameters
    ----------
    page : Page
        Page holding the rendered coupon.

    Note
    ----
    The notice is answered through its own published button, and its elements
    are removed when it renders without one, so the coupon stays reachable in
    either case.
    """
    button = page.locator(CONSENT_BUTTON_SELECTOR).first
    if button.count() and button.is_visible():
        _click_consent(page, button)
        return
    page.evaluate(REMOVE_CONSENT_SCRIPT)


def _click_consent(page: Page, button: Locator) -> None:
    """
    Click the accept button of the cookie notice.

    Parameters
    ----------
    page : Page
        Page holding the rendered coupon.
    button : Locator
        Accept button of the cookie notice.

    Note
    ----
    A notice that cannot be clicked within its timeout is removed instead, so a
    slow banner never costs a whole coupon.
    """
    try:
        button.click(timeout=SWITCHER_TIMEOUT_MS)
    except PlaywrightError:
        page.evaluate(REMOVE_CONSENT_SCRIPT)
        return
    page.wait_for_timeout(CONSENT_SETTLE_MS)


def _select_result_market(page: Page) -> None:
    """
    Ask a coupon for its plain match-result market when it offers one.

    Parameters
    ----------
    page : Page
        Page holding the rendered coupon.

    Note
    ----
    A coupon that publishes a single market offers no switcher at all, and its
    own market is captured unchanged.
    """
    switcher = page.locator(SWITCHER_BUTTON_SELECTOR).first
    if not switcher.count():
        return
    switcher.click(timeout=SWITCHER_TIMEOUT_MS)
    page.wait_for_timeout(SWITCHER_SETTLE_MS)
    _choose_result_option(page)


def _choose_result_option(page: Page) -> None:
    """
    Click the plain match-result option of an open market switcher.

    Parameters
    ----------
    page : Page
        Page holding the open market switcher.

    Note
    ----
    The switcher is closed again when it offers no plain result option, so the
    coupon keeps rendering the market it opened with.
    """
    for selector in RESULT_OPTION_SELECTORS:
        option = page.locator(selector).first
        if option.count():
            option.click(timeout=SWITCHER_TIMEOUT_MS)
            page.wait_for_timeout(SWITCHER_SETTLE_MS)
            return
    page.keyboard.press("Escape")


def _record_card_payload(holder: list[str]) -> Callable[[Any], None]:
    """
    Build a response listener that keeps every published card document.

    Parameters
    ----------
    holder : list[str]
        Mutable list the listener appends the payloads to.

    Returns
    -------
    Callable[[Any], None]
        Listener suitable for a Playwright response event.

    Note
    ----
    Every payload is kept because a coupon publishes its cards in batches, and
    each batch carries different events.
    """

    def listener(response: Any) -> None:
        """
        Keep the card payload of one captured response.

        Parameters
        ----------
        response : Any
            Playwright response the page produced.
        """
        if CARDS_PATH_MARKER not in response.url:
            return
        try:
            holder.append(response.text())
        except Exception:  # noqa: BLE001 - a body can expire before it is read
            return

    return listener


def _merge_cards(bodies: list[str]) -> list[dict]:
    """
    Merge the card documents of every captured payload.

    Parameters
    ----------
    bodies : list[str]
        Captured response texts.

    Returns
    -------
    list[dict]
        One card document per card, holding the richest version that was
        published, in first-seen order.
    """
    merged: dict[str, dict] = {}
    for body in bodies:
        for card in _cards_of(body):
            _keep_richest(merged, card)
    return list(merged.values())


def _cards_of(body: str) -> list[dict]:
    """
    Read the card documents of one captured payload.

    Parameters
    ----------
    body : str
        Captured response text.

    Returns
    -------
    list[dict]
        Event card documents, or an empty list when the payload is absent, is
        not JSON, or holds no card.
    """
    try:
        document = json.loads(body)
    except json.JSONDecodeError:
        return []
    documents = document if isinstance(document, list) else [document]
    cards: list[dict] = []
    for item in documents:
        data = item.get("data") if isinstance(item, dict) else None
        if isinstance(data, dict):
            cards.extend(_event_cards(data.get(CARDS_FIELD)))
    return cards


def _event_cards(nodes: Any) -> list[dict]:
    """
    Keep the event cards of one response field.

    Parameters
    ----------
    nodes : Any
        Value of the response field holding card documents.

    Returns
    -------
    list[dict]
        Card documents carrying a market, ignoring the other card types.
    """
    if not isinstance(nodes, list):
        return []
    return [
        node
        for node in nodes
        if isinstance(node, dict) and node.get("__typename") == EVENT_CARD_TYPE
    ]


def _keep_richest(merged: dict[str, dict], card: dict) -> None:
    """
    Store a card document, replacing an emptier version of the same card.

    Parameters
    ----------
    merged : dict[str, dict]
        Card documents collected so far, keyed by card urn.
    card : dict
        Card document to store.

    Note
    ----
    A coupon re-publishes a card whenever its market changes, and a batch can
    arrive before the prices are attached, so the version holding more priced
    runners wins. A card published without a urn is kept under its own key,
    because two such cards cannot be told apart.
    """
    key = str(card.get("urn") or "")
    if not key:
        merged[str(len(merged))] = card
        return
    if key not in merged or _priced_runner_count(card) > _priced_runner_count(merged[key]):
        merged[key] = card


def _priced_runner_count(card: dict) -> int:
    """
    Count the runners of a card that already carry a price.

    Parameters
    ----------
    card : dict
        Card document to measure.

    Returns
    -------
    int
        Number of runners of the card's sportsbook market that hold a decimal
        price.
    """
    market = ((card.get("displayRunners") or {}).get("sportsbook") or {}).get("market") or {}
    runners = market.get("sportsbookRunners") or []
    return sum(1 for runner in runners if (runner.get("odds") or {}).get("decimal"))

