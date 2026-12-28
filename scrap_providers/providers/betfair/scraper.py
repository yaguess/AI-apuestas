"""Read-only Playwright capture of Betfair's public pre-match coupons.

Betfair.es refuses plain HTTP clients and serves its sportsbook as a
single-page application whose coupons arrive as card documents from the
provider's own GraphQL endpoint. The capture therefore drives the rendered
page and records the documents the app itself requests, rather than composing
requests.

The sports are read from the app's own sport menu, and each sport page links the
coupons and competitions it is split into. A sport page prices only some of its
events, or none at all, so those linked pages are visited as well.

A coupon opens on the market the provider recommends, which for football is a
result variant carrying a two-goal advantage rather than the plain result, so
the capture asks the coupon's own market switcher for a plain result market
before it records anything. Capturing stops at the card checkpoint: the merged
card documents are written verbatim, and parsing plus storage are a later step
that reads the file this module returns.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, NamedTuple
from urllib.parse import unquote

from playwright.sync_api import BrowserContext, Locator, Page
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from ...common_functions.browser import IMAGE_FREE_ARGUMENTS
from ...common_functions.constants import DEFAULT_TIMEOUT_MS, USER_AGENT
from .errors import BetfairError
from .parser import RESULT_MARKET_TYPES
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
FOOTBALL_PATH = "/apuestas/f%C3%BAtbol/s-1"

# What: Base every link of the app is relative to.
# Business rule: The app publishes its links relative to this base rather than
# to the page they appear on.
# Format: Absolute HTTPS URL with a trailing slash.
LINK_BASE_URL = f"{BASE_URL}/apuestas/"

# What: Pattern of a sport link of the app's menu.
# Business rule: The menu is the only source of sport routes, so a sport the
# provider adds is captured without a code change.
# Format: Regular expression whose groups are the sport slug and provider id.
SPORT_LINK_PATTERN = re.compile(r"^(?P<sport>[^/:]+)/s-(?P<sport_id>\d+)$")

# What: Pattern of a competition link.
# Business rule: Pages also promote competitions of other sports, so the link
# must be matched together with the sport it belongs to.
# Format: Regular expression whose first group is the sport slug.
COMPETITION_LINK_PATTERN = re.compile(r"^(?P<sport>[^/:]+)/[^/]+/c-\d+$")

# What: Pattern of a coupon link.
# Business rule: A coupon such as today's matches spans several competitions and
# names the provider id of its sport.
# Format: Regular expression whose first group is the provider sport id.
COUPON_LINK_PATTERN = re.compile(r"^cuotas/[^/]+/cpn-[^/?]+/s/(?P<sport_id>\d+)(?:\?|$)")

# What: Provider sport ids that never price a two-participant result.
# Business rule: Racing, golf, motorsport, cycling, politics, and specials only
# sell outrights, so their pages hold no quote.
# Format: Frozenset of provider sport ids as they appear in the links.
OUTRIGHT_SPORT_IDS = frozenset({"3", "7", "8", "10", "11", "4339", "2378961"})

# What: Greatest number of linked pages visited for one sport.
# Business rule: Football links dozens of minor competitions, and the bound keeps
# one sport from using up the time of the others. Coupons come first because
# each one spans several competitions.
# Units: Count of pages.
MAX_PAGES_PER_SPORT = 15

# What: Script reading every link the open page renders.
# Business rule: Sport, coupon, and competition routes are discovered rather than
# assumed.
# Format: JavaScript expression evaluated in the page.
PAGE_LINKS_SCRIPT = (
    "() => [...new Set([...document.querySelectorAll('a[href]')]"
    ".map(node => node.getAttribute('href')))]"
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

# What: Type name of the legal-notice card closing every page.
# Business rule: The provider publishes it with the page's own layout, so it
# tells a page without match prices from a page that failed to load.
# Format: GraphQL type name in quotes, as it appears in a payload.
FOOTER_CARD_MARKER = '"RegulatoryCard"'

# What: Longest wait for a page to publish its cards.
# Business rule: The app renders its shell first and requests its cards after,
# which takes many seconds on a busy computer.
# Units: Milliseconds.
PAGE_WAIT_MS = 25_000

# What: Interval between checks that a page is still publishing cards.
# Business rule: Cards arrive in batches, so the page is polled until they stop.
# Units: Milliseconds.
CARD_POLL_MS = 700

# What: Number of polls without a new response that end a wait for cards.
# Business rule: Batches arrive a few seconds apart, so several quiet polls are
# needed before a page can be called finished.
# Units: Count of consecutive polls.
QUIET_POLLS = 5

# What: Distance scrolled down a page per step.
# Business rule: The app only requests the cards that come into view.
# Units: CSS pixels.
SCROLL_STEP_PX = 3_500

# What: Greatest number of scroll steps used on one page.
# Business rule: Bounds a page that keeps growing.
# Units: Count of steps.
SCROLL_STEPS = 12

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


class PageVisit(NamedTuple):
    """
    What one visited page published.

    Parameters
    ----------
    cards : list[dict]
        Merged card documents of the page.
    links : list[str]
        Links the page rendered.
    is_complete : bool
        Whether the page loaded, even when it holds no card.
    """

    cards: list[dict]
    links: list[str]
    is_complete: bool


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
        browser = playwright.chromium.launch(headless=headless, args=IMAGE_FREE_ARGUMENTS)
        try:
            context = browser.new_context(
                user_agent=USER_AGENT,
                viewport=COUPON_VIEWPORT,
                **CAPTURE_CONTEXT_SETTINGS,
            )
            coupons = _captured_coupons(context, url, timeout_ms)
        finally:
            browser.close()
    if not coupons:
        raise BetfairScrapeError("No Betfair coupon published a card document")
    return json.dumps({COUPONS_KEY: coupons}, ensure_ascii=False)


class _PageWalk:
    """
    One live capture while the app's pages are walked.

    Parameters
    ----------
    context : BrowserContext
        Browser context the capture pages are created in.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    """

    def __init__(self, context: BrowserContext, timeout_ms: int) -> None:
        self.context = context
        self.timeout_ms = timeout_ms
        self.visits: dict[str, PageVisit] = {}

    def visit(self, url: str) -> PageVisit:
        """
        Capture a page, unless the walk already captured it.

        Parameters
        ----------
        url : str
            Page URL to open.

        Returns
        -------
        PageVisit
            Cards and links the page published.

        Note
        ----
        A page that did not finish loading is opened once more; one that loaded
        without match prices is not.
        """
        if url in self.visits:
            return self.visits[url]
        visit = _visit_page(self.context, url, self.timeout_ms)
        if not visit.is_complete:
            visit = _visit_page(self.context, url, self.timeout_ms)
        self.visits[url] = visit
        return visit

    def visit_sport(self, link: str) -> None:
        """
        Capture a sport page and the coupons and competitions it links to.

        Parameters
        ----------
        link : str
            Menu link of the sport.
        """
        sport = self.visit(_absolute_url(link))
        for page_link in _sport_pages(sport.links, link)[:MAX_PAGES_PER_SPORT]:
            self.visit(_absolute_url(page_link))

    def coupons(self) -> list[dict[str, Any]]:
        """
        List the pages that published a card.

        Returns
        -------
        list[dict[str, Any]]
            One entry per page, holding its URL and card documents.
        """
        return [
            {COUPON_URL_KEY: url, CARDS_KEY: visit.cards}
            for url, visit in self.visits.items()
            if visit.cards
        ]


def _captured_coupons(
    context: BrowserContext,
    url: str,
    timeout_ms: int,
) -> list[dict[str, Any]]:
    """
    Capture the cards of every sport the app's menu offers.

    Parameters
    ----------
    context : BrowserContext
        Browser context the capture pages are created in.
    url : str
        Coupon URL the caller asked for, whose menu names the sports.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    list[dict[str, Any]]
        One entry per page that published a card, holding the page URL and its
        captured card documents.
    """
    walk = _PageWalk(context, timeout_ms)
    for link in _sport_links(walk.visit(url).links):
        walk.visit_sport(link)
    return walk.coupons()


def _absolute_url(link: str) -> str:
    """
    Resolve a link of the app into the page it names.

    Parameters
    ----------
    link : str
        Link as the app renders it.

    Returns
    -------
    str
        Absolute URL to open.
    """
    return f"{LINK_BASE_URL}{link}"


def _sport_links(links: list[str]) -> list[str]:
    """
    Read the sport links of the app's menu.

    Parameters
    ----------
    links : list[str]
        Links a page rendered.

    Returns
    -------
    list[str]
        Links of the sports that can price a match, in menu order.
    """
    matches = (SPORT_LINK_PATTERN.match(link) for link in links)
    return list(
        dict.fromkeys(
            match.string
            for match in matches
            if match and match.group("sport_id") not in OUTRIGHT_SPORT_IDS
        )
    )


def _sport_pages(links: list[str], sport_link: str) -> list[str]:
    """
    Read the coupons and competitions a sport page links to.

    Parameters
    ----------
    links : list[str]
        Links the sport page rendered.
    sport_link : str
        Menu link of the sport itself.

    Returns
    -------
    list[str]
        Links belonging to the sport, coupons before competitions.
    """
    sport = SPORT_LINK_PATTERN.match(sport_link)
    if sport is None:
        return []
    coupons = [
        link
        for link in links
        if (match := COUPON_LINK_PATTERN.match(unquote(link)))
        and match.group("sport_id") == sport.group("sport_id")
    ]
    competitions = [
        link
        for link in links
        if (match := COMPETITION_LINK_PATTERN.match(link))
        and match.group("sport") == sport.group("sport")
    ]
    return list(dict.fromkeys(coupons + competitions))


def _visit_page(context: BrowserContext, url: str, timeout_ms: int) -> PageVisit:
    """
    Capture the cards and links one page publishes.

    Parameters
    ----------
    context : BrowserContext
        Browser context the capture page is created in.
    url : str
        Page URL to open.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    PageVisit
        Captured cards and links, both possibly empty.

    Note
    ----
    A page can be unavailable or time out; whatever it published until then is
    kept so the remaining pages are still captured.
    """
    page = context.new_page()
    held: list[str] = []
    links: list[str] = []
    is_complete = False
    page.on("response", _record_card_payload(held))
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        _await_cards(page, held)
        links.extend(page.evaluate(PAGE_LINKS_SCRIPT))
        _publish_every_card(page, held)
        is_complete = _page_is_rendered(page, held)
    except PlaywrightError:
        is_complete = bool(_merge_cards(held))
    finally:
        page.close()
    return PageVisit(cards=_merge_cards(held), links=links, is_complete=is_complete)


def _publish_every_card(page: Page, held: list[str]) -> None:
    """
    Make a rendered page request the result card of every event it lists.

    Parameters
    ----------
    page : Page
        Page holding the rendered coupon.
    held : list[str]
        Mutable list the response listener appends the payloads to.
    """
    _settle_consent(page)
    _request_result_market(page, held)
    _scroll_cards(page, held)


def _await_cards(page: Page, held: list[str]) -> None:
    """
    Wait until a page has published its cards and gone quiet.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    held : list[str]
        Mutable list the response listener appends the payloads to.

    Note
    ----
    A page without any priced card ends the wait once it is rendered and no
    further payload arrives.
    """
    waited = 0
    quiet = 0
    known = 0
    while waited < PAGE_WAIT_MS and quiet < QUIET_POLLS:
        page.wait_for_timeout(CARD_POLL_MS)
        waited += CARD_POLL_MS
        ready = _page_is_rendered(page, held)
        quiet = quiet + 1 if ready and len(held) == known else 0
        known = len(held)


def _page_is_rendered(page: Page, held: list[str]) -> bool:
    """
    Report whether a page finished loading its own content.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    held : list[str]
        Payloads the page published so far.

    Returns
    -------
    bool
        True when the page published a card, or shows that it has none.

    Note
    ----
    A sport page without cards must render its own links. Any other page has no
    such links, so its closing card is what proves that it loaded.
    """
    if _merge_cards(held):
        return True
    if SPORT_LINK_PATTERN.match(page.url.removeprefix(LINK_BASE_URL)):
        return _links_are_rendered(page)
    return any(FOOTER_CARD_MARKER in body for body in held)


def _links_are_rendered(page: Page) -> bool:
    """
    Report whether a sport page rendered the links to its own events.

    Parameters
    ----------
    page : Page
        Page the capture drives.

    Returns
    -------
    bool
        True when the page links a coupon or a competition of its own sport.

    Note
    ----
    Every page promotes competitions of other sports before its own content is
    ready, so those links say nothing about the page.
    """
    sport_link = page.url.removeprefix(LINK_BASE_URL)
    return bool(_sport_pages(page.evaluate(PAGE_LINKS_SCRIPT), sport_link))


def _request_result_market(page: Page, held: list[str]) -> None:
    """
    Bring a rendered coupon to its plain match-result market.

    Parameters
    ----------
    page : Page
        Page holding the rendered coupon.
    held : list[str]
        Mutable list the response listener appends the payloads to.

    Note
    ----
    A coupon whose cards already carry the result needs no switch, and changing
    the market makes the app request every visible card again.
    """
    cards = _merge_cards(held)
    if cards and all(_carries_result(card) for card in cards):
        return
    known = len(held)
    _select_result_market(page)
    for _ in range(QUIET_POLLS):
        page.wait_for_timeout(CARD_POLL_MS)
        if len(held) > known:
            return


def _scroll_cards(page: Page, held: list[str]) -> None:
    """
    Scroll a page until it stops publishing further cards.

    Parameters
    ----------
    page : Page
        Page holding the rendered coupon.
    held : list[str]
        Mutable list the response listener appends the payloads to.
    """
    page.mouse.move(COUPON_VIEWPORT["width"] // 2, COUPON_VIEWPORT["height"] // 4)
    quiet = 0
    for _ in range(SCROLL_STEPS):
        known = len(held)
        page.mouse.wheel(0, SCROLL_STEP_PX)
        page.wait_for_timeout(CARD_POLL_MS)
        quiet = quiet + 1 if len(held) == known else 0
        if quiet >= QUIET_POLLS - 2:
            return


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
        Event card documents, or an empty list when the payload is not JSON or
        holds no card.
    """
    try:
        document = json.loads(body)
    except json.JSONDecodeError:
        return []
    return list(_event_cards(document))


def _event_cards(node: Any) -> Iterator[dict]:
    """
    Walk a captured payload for its event cards.

    Parameters
    ----------
    node : Any
        Part of the payload to walk.

    Returns
    -------
    Iterator[dict]
        Card documents carrying a market, in payload order.

    Note
    ----
    The first cards of a coupon arrive nested inside its card group and only the
    later ones arrive on their own, so a small coupon would be missed entirely
    by reading the top level alone.
    """
    if isinstance(node, dict):
        if node.get("__typename") == EVENT_CARD_TYPE:
            yield node
            return
        node = list(node.values())
    if isinstance(node, list):
        for child in node:
            yield from _event_cards(child)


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
    arrive before the prices are attached, so the plain result wins over any
    other market, and then the version holding more priced runners. A card published without a urn is kept under its own key,
    because two such cards cannot be told apart.
    """
    key = str(card.get("urn") or "")
    if not key:
        merged[str(len(merged))] = card
        return
    if key not in merged or _card_rank(card) > _card_rank(merged[key]):
        merged[key] = card


def _card_market(card: dict) -> dict:
    """
    Read the sportsbook market of a card.

    Parameters
    ----------
    card : dict
        Card document to read.

    Returns
    -------
    dict
        The card's sportsbook market, or an empty dict when it carries none.
    """
    return ((card.get("displayRunners") or {}).get("sportsbook") or {}).get("market") or {}


def _carries_result(card: dict) -> bool:
    """
    Report whether a card carries the plain match-result market.

    Parameters
    ----------
    card : dict
        Card document to read.

    Returns
    -------
    bool
        True when the market type is one the parser accepts.
    """
    return _card_market(card).get("marketType") in RESULT_MARKET_TYPES


def _card_rank(card: dict) -> tuple[bool, int]:
    """
    Rank a card by how useful its market is.

    Parameters
    ----------
    card : dict
        Card document to rank.

    Returns
    -------
    tuple[bool, int]
        Whether the card carries the plain result, then how many of its runners
        hold a decimal price.
    """
    runners = _card_market(card).get("sportsbookRunners") or []
    priced = sum(1 for runner in runners if (runner.get("odds") or {}).get("decimal"))
    return _carries_result(card), priced
