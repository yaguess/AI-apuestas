"""Read-only Playwright capture of Dafabet's public pre-match coupons.

Dafabet serves its sportsbook as a single-page application whose prices arrive
as JSON documents from the provider's own endpoint. The SPA only requests the
sport currently selected, and the endpoint rejects a request whose parameter set
does not match that sport, so the capture reproduces the app's own navigation
and records the payload the app itself asks for rather than composing requests.

Capturing stops at the JSON checkpoint: the merged payload is written verbatim
and parsing, plus storage, are a later step that reads the file this module
returns.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from playwright.sync_api import BrowserContext, Page
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from ...common_functions.browser import IMAGE_FREE_ARGUMENTS
from ...common_functions.constants import DEFAULT_TIMEOUT_MS, USER_AGENT
from .errors import DafabetError
from .storage import save_raw_json

# What: Dafabet public pre-match football coupon.
# Use case: Default navigation target for live captures; the rest of the walk
# starts from the sport navigation this page renders.
# Format: Absolute HTTPS URL.
DEFAULT_URL = "https://www.dafabet.es/es/sports/soccer"

# What: Origin the sport navigation links are resolved against.
# Use case: Relative routes discovered in the page are resolved against it.
# Format: Absolute HTTPS origin without a trailing slash.
BASE_URL = "https://www.dafabet.es"

# What: Path prefix of the provider's event endpoint.
# Business rule: Only this endpoint publishes the pre-match event documents the
# parser reads, so no other traffic is retained.
# Format: Absolute path fragment.
EVENTS_PATH = "/dsb/xapi/rest/events"

# What: Query marker selecting the pre-match period.
# Business rule: The same endpoint also serves in-play events, which the schema
# does not model, so the capture keeps only pre-match payloads.
# Format: Query fragment including its parameter name.
PRE_MATCH_MARKER = "periodType=PRE_MATCH"

# What: Pattern of the sport an event request asks for.
# Business rule: Each payload is filed under the sport its own request names, so
# prices that arrive late are never recorded under another sport.
# Format: Regular expression whose first group is the provider sport id.
REQUESTED_SPORT_PATTERN = re.compile(r"[?&]eventPathIds=(?P<sport_id>\d+)(?:&|$)")

# What: Pattern of a sport navigation route.
# Business rule: The provider's sport routes are the only way to learn each
# sport's own endpoint parameters, so they are discovered from the page.
# Format: Regular expression whose first group is the provider sport id.
SPORT_LINK_PATTERN = re.compile(r"/sports/(?P<sport_id>\d+)-[A-Z0-9]+/?$")

# What: Locale and timezone asked of the captured browser.
# Business rule: Market names and coupon labels must match the Spanish market
# the quotes describe.
# Format: Dict of Playwright browser-context options.
CAPTURE_CONTEXT_SETTINGS = {"locale": "es-ES", "timezone_id": "Europe/Madrid"}

# What: Viewport asked of the captured browser.
# Business rule: The coupon renders its navigation only at a desktop width.
# Format: Dict with the pixel width and height of the page.
COUPON_VIEWPORT = {"width": 1440, "height": 1200}

# What: Longest wait for a coupon page to request its prices.
# Business rule: The SPA requests its prices some seconds after the shell
# renders; the capture moves on as soon as they arrive, and a sport that never
# requests any is skipped after this wait.
# Units: Milliseconds.
COUPON_TIMEOUT_MS = 12_000

# What: Interval between checks that the prices have arrived.
# Units: Milliseconds.
COUPON_POLL_MS = 250

# What: Longest wait for the first coupon page to show its sports and prices.
# Business rule: The landing page also resolves consent and navigation before
# any sport route is discoverable; the capture moves on as soon as the sport
# links have settled and the page's own prices have arrived.
# Units: Milliseconds.
LANDING_TIMEOUT_MS = 12_000

# What: Consecutive equal, non-zero link counts that mean the navigation settled.
# Units: Number of polls.
LANDING_SETTLED_POLLS = 4

# What: Longest wait for the prices of a sport opened inside the running app.
# Business rule: The app usually answers within a second; a sport that does not
# is loaded in full instead, so a short wait never loses it.
# Units: Milliseconds.
IN_APP_TIMEOUT_MS = 5_000

# What: JavaScript function that follows one of the app's own sport links.
# Business rule: The app shows the sport without loading again only when its own
# link is followed; changing the address alone requests no prices.
# Format: JavaScript arrow function taking an absolute URL and returning whether
# the link was found.
FOLLOW_LINK_SCRIPT = """
(address) => {
    const link = [...document.querySelectorAll('a')].find(item => item.href === address);
    if (link) link.click();
    return Boolean(link);
}
"""

# What: JSON key holding the captured events, grouped by provider sport id.
# Business rule: The parser reads this key, and grouping by sport preserves the
# route each document was captured from.
# Format: Lowercase object key.
SPORTS_KEY = "sports"


class DafabetScrapeError(DafabetError):
    """A live capture failed or returned no trustworthy payload."""


def scrape_dafabet(
    *,
    data_dir: Path,
    headless: bool = True,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str = DEFAULT_URL,
) -> tuple[Path, str]:
    """
    Capture public Dafabet sport coupons and save the raw payload.

    Parameters
    ----------
    data_dir : Path
        Root directory for raw captures.
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        Dafabet coupon URL to discover the sport navigation from.

    Returns
    -------
    tuple[Path, str]
        Saved raw payload path and the URL the capture started from.

    Raises
    ------
    DafabetScrapeError
        If the coupon cannot be opened or no sport yields a usable payload.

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
    Render every public sport coupon and merge the payloads they request.

    Parameters
    ----------
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        Dafabet coupon URL to discover the sport navigation from.

    Returns
    -------
    str
        Merged JSON payload holding each sport's captured event documents.

    Raises
    ------
    DafabetScrapeError
        If the landing coupon cannot be opened or no sport requests events.
    """
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless, args=IMAGE_FREE_ARGUMENTS)
        try:
            context = browser.new_context(
                user_agent=USER_AGENT,
                viewport=COUPON_VIEWPORT,
                **CAPTURE_CONTEXT_SETTINGS,
            )
            return _capture_sports(context, url, timeout_ms)
        finally:
            browser.close()


def _capture_sports(context: BrowserContext, url: str, timeout_ms: int) -> str:
    """
    Visit every discoverable sport coupon and collect its event payload.

    Parameters
    ----------
    context : BrowserContext
        Browser context the capture pages are created in.
    url : str
        Dafabet coupon URL to discover the sport navigation from.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    str
        Merged JSON payload holding each sport's captured event documents.

    Raises
    ------
    DafabetScrapeError
        If the landing coupon cannot be opened or no sport requests events.
    """
    page = context.new_page()
    page.set_default_timeout(timeout_ms)
    payloads: dict[str, str] = {}
    page.on("response", _record_events_payloads(payloads))
    try:
        links = _open_landing(page, url, timeout_ms, payloads)
        if not links:
            raise DafabetScrapeError("No public sport routes were discovered")
        sports = _collect_sports(page, links, timeout_ms, payloads)
    finally:
        page.close()
    if not sports:
        raise DafabetScrapeError("No sport coupon returned a pre-match payload")
    return json.dumps({SPORTS_KEY: sports}, ensure_ascii=False)


def _open_landing(
    page: Page,
    url: str,
    timeout_ms: int,
    payloads: dict[str, str],
) -> list[tuple[str, str]]:
    """
    Open the landing coupon and wait for its navigation and prices.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    url : str
        Dafabet coupon URL to open.
    timeout_ms : int
        Maximum wait in milliseconds for navigation.
    payloads : dict[str, str]
        Event payloads received so far, keyed by provider sport id.

    Returns
    -------
    list[tuple[str, str]]
        Pairs of provider sport id and absolute route URL, in page order.

    Raises
    ------
    DafabetScrapeError
        If the coupon cannot be opened.
    """
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    except PlaywrightError as exc:
        raise DafabetScrapeError(f"Could not open the Dafabet coupon {url}: {exc}") from exc
    links: list[tuple[str, str]] = []
    waited = settled = 0
    while waited < LANDING_TIMEOUT_MS and not (payloads and settled >= LANDING_SETTLED_POLLS):
        page.wait_for_timeout(COUPON_POLL_MS)
        waited += COUPON_POLL_MS
        found = _sport_links(page)
        settled = settled + 1 if found and found == links else 0
        links = found
    return links


def _sport_links(page: Page) -> list[tuple[str, str]]:
    """
    Read the public sport routes of the rendered coupon.

    Parameters
    ----------
    page : Page
        Page holding the rendered sport navigation.

    Returns
    -------
    list[tuple[str, str]]
        Pairs of provider sport id and absolute route URL, in page order.

    Note
    ----
    The provider files boxing and mixed martial arts under one coupon, so routes
    are keyed by their sport id rather than by their label.
    """
    hrefs = page.locator("a").evaluate_all(
        "elements => elements.map(element => element.href).filter(Boolean)"
    )
    found: dict[str, str] = {}
    for href in hrefs:
        match = SPORT_LINK_PATTERN.search(href)
        if match is None:
            continue
        found.setdefault(match.group("sport_id"), href)
    return list(found.items())


def _collect_sports(
    page: Page,
    links: list[tuple[str, str]],
    timeout_ms: int,
    payloads: dict[str, str],
) -> dict[str, list[dict]]:
    """
    Capture each sport coupon's pre-match event documents.

    Parameters
    ----------
    page : Page
        Page the capture drives, already showing the landing coupon.
    links : list[tuple[str, str]]
        Pairs of provider sport id and route URL to visit.
    timeout_ms : int
        Maximum wait in milliseconds for navigation.
    payloads : dict[str, str]
        Event payloads received so far, keyed by provider sport id; the page's
        response listener keeps adding to it.

    Returns
    -------
    dict[str, list[dict]]
        Captured event documents keyed by provider sport id.

    Note
    ----
    A route can be unavailable, time out, or offer no priced market; such a
    coupon is skipped so the remaining sports are still captured.
    """
    for sport_id, link in links:
        _request_sport(page, sport_id, link, timeout_ms, payloads)
    sports: dict[str, list[dict]] = {}
    for sport_id, _link in links:
        events = _decode_events(payloads.get(sport_id))
        if events:
            sports[sport_id] = events
    return sports


def _request_sport(
    page: Page,
    sport_id: str,
    link: str,
    timeout_ms: int,
    payloads: dict[str, str],
) -> None:
    """
    Make the app request one sport's prices, unless they already arrived.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    sport_id : str
        Provider sport id whose prices are wanted.
    link : str
        Sport route URL to open.
    timeout_ms : int
        Maximum wait in milliseconds for navigation.
    payloads : dict[str, str]
        Event payloads received so far, keyed by provider sport id.

    Note
    ----
    The sport is opened inside the running app first, which takes about a second
    instead of the several a full load needs. The full load remains the fallback.
    """
    if sport_id in payloads:
        return
    try:
        if page.evaluate(FOLLOW_LINK_SCRIPT, link) and _await_payload(
            page, sport_id, payloads, IN_APP_TIMEOUT_MS
        ):
            return
    except PlaywrightError:
        pass
    try:
        page.goto(link, wait_until="domcontentloaded", timeout=timeout_ms)
        _await_payload(page, sport_id, payloads, COUPON_TIMEOUT_MS)
    except PlaywrightError:
        return


def _await_payload(
    page: Page,
    sport_id: str,
    payloads: dict[str, str],
    limit_ms: int,
) -> bool:
    """
    Wait until one sport's prices have arrived.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    sport_id : str
        Provider sport id whose prices are wanted.
    payloads : dict[str, str]
        Event payloads received so far, keyed by provider sport id.
    limit_ms : int
        Longest wait in milliseconds.

    Returns
    -------
    bool
        True when the prices arrived within the limit.
    """
    waited = 0
    while sport_id not in payloads and waited < limit_ms:
        page.wait_for_timeout(COUPON_POLL_MS)
        waited += COUPON_POLL_MS
    return sport_id in payloads


def _record_events_payloads(payloads: dict[str, str]) -> Callable[[Any], None]:
    """
    Build a response listener that keeps each sport's first pre-match payload.

    Parameters
    ----------
    payloads : dict[str, str]
        Mapping of provider sport id to payload text the listener adds to.

    Returns
    -------
    Callable[[Any], None]
        Listener suitable for a Playwright response event.

    Note
    ----
    Only the first payload per sport is kept: a coupon refreshes its prices, and
    a later refresh would describe the same events. A refused request is not
    kept, so its sport is still loaded in full.
    """

    def listener(response: Any) -> None:
        """
        Keep a response when it is a sport's first pre-match event payload.

        Parameters
        ----------
        response : Any
            Playwright response the page produced.
        """
        if EVENTS_PATH not in response.url or PRE_MATCH_MARKER not in response.url:
            return
        requested = REQUESTED_SPORT_PATTERN.search(response.url)
        if requested is None or requested.group("sport_id") in payloads or not response.ok:
            return
        try:
            body = response.text()
        except Exception:
            return
        payloads.setdefault(requested.group("sport_id"), body)

    return listener


def _decode_events(body: str | None) -> list[dict]:
    """
    Read a captured payload into its event documents.

    Parameters
    ----------
    body : str or None
        Captured response text.

    Returns
    -------
    list[dict]
        Event documents, or an empty list when the payload is absent or is not
        a JSON array.
    """
    if not body:
        return []
    try:
        document = json.loads(body)
    except json.JSONDecodeError:
        return []
    return document if isinstance(document, list) else []

