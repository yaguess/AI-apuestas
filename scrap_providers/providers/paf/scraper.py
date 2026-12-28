"""Read-only Playwright capture of PAF's public pre-match coupons.

PAF serves its sportsbook as a Kambi-powered single-page application. The app
asks PAF's own gateway for the sport currently selected, and that listing
carries every event of the hub together with every market the provider prices
for it. Which competition a sport hub resolves to is decided by the app, so the
capture reproduces the app's own navigation and records the payloads the app
itself requests rather than composing requests of its own.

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
from .errors import PafError
from .storage import save_raw_json

# What: PAF public sportsbook entry that renders the sport navigation.
# Use case: Default navigation target for live captures; every sport hub route
# the capture visits is discovered from the navigation this page renders.
# Format: Absolute HTTPS URL.
DEFAULT_URL = "https://www.paf.es/apuestas"

# What: Route prefix the sport hubs are addressed through.
# Business rule: The sportsbook is a hash-routed single-page app, so a hub is
# reached by appending its route to the entry page rather than by a new path.
# Format: Hash route fragment without the leading sport slug.
SPORT_ROUTE_PREFIX = "#/sports-hub/"

# What: Pattern of a sport hub navigation route.
# Business rule: Nested routes address a single competition and are not hubs of
# their own, so only the one-segment routes are captured.
# Format: Regular expression whose ``sport`` group is the provider sport slug.
SPORT_LINK_PATTERN = re.compile(r"#/?sports-hub/(?P<sport>[a-z0-9_]+)/?$")

# What: Path fragment identifying a hub listing on the provider gateway.
# Business rule: Only this endpoint publishes the event documents the parser
# reads, so no other traffic is retained.
# Format: Absolute path fragment.
LISTING_PATH_MARKER = "/listView/"

# What: File name of the hub listing the app requests.
# Business rule: The same endpoint also serves competition, category, and
# event-type documents, none of which the parser reads.
# Format: Lowercase JSON file name.
LISTING_FILE_NAME = "matches.json"

# What: Locale and timezone asked of the captured browser.
# Business rule: Market names and coupon labels must match the Spanish market
# the quotes describe, and kickoff labels are rendered in it.
# Format: Dict of Playwright browser-context options.
CAPTURE_CONTEXT_SETTINGS = {"locale": "es-ES", "timezone_id": "Europe/Madrid"}

# What: Viewport asked of the captured browser.
# Business rule: The sportsbook renders its full sport navigation only at a
# desktop width.
# Format: Dict with the pixel width and height of the page.
COUPON_VIEWPORT = {"width": 1440, "height": 1200}

# What: Settling time after the sportsbook entry page opens.
# Business rule: The app resolves consent and then its sport navigation, so the
# links are first read after this rest.
# Units: Milliseconds.
LANDING_SETTLE_MS = 9_000

# What: Longest extra wait for the sport navigation to finish rendering.
# Business rule: On a busy computer the navigation arrives late or in parts, and
# reading it early silently loses whole sports.
# Units: Milliseconds.
NAVIGATION_TIMEOUT_MS = 45_000

# What: Interval between two readings of the sport navigation.
# Business rule: Two equal readings mean that the navigation is complete.
# Units: Milliseconds.
NAVIGATION_POLL_MS = 1_500

# What: Longest time to wait for a sport hub to request its listing.
# Business rule: A hub that serves no events makes no request at all, so the
# capture moves on rather than failing the whole run. The wait ends as soon as
# the listing arrives, so only empty hubs cost all of it.
# Units: Milliseconds.
HUB_RESPONSE_TIMEOUT_MS = 20_000

# What: Settling time after a hub listing arrives.
# Business rule: A hub can request a second listing for its headline
# competition, and both documents describe events the parser should see.
# Units: Milliseconds.
HUB_SETTLE_MS = 1_500

# What: JSON key holding the captured events, grouped by sport hub.
# Business rule: The parser reads this key, and grouping by hub preserves the
# route each document was captured from.
# Format: Lowercase object key.
SPORTS_KEY = "sports"


class PafScrapeError(PafError):
    """A live capture failed or returned no trustworthy payload."""


def scrape_paf(
    *,
    data_dir: Path,
    headless: bool = True,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str = DEFAULT_URL,
) -> tuple[Path, str]:
    """
    Capture public PAF sport hubs and save the raw payload.

    Parameters
    ----------
    data_dir : Path
        Root directory for raw captures.
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        PAF sportsbook URL to discover the sport navigation from.

    Returns
    -------
    tuple[Path, str]
        Saved raw payload path and the URL the capture started from.

    Raises
    ------
    PafScrapeError
        If the sportsbook cannot be opened or no hub yields a listing.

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
    Render every public sport hub and merge the listings they request.

    Parameters
    ----------
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        PAF sportsbook URL to discover the sport navigation from.

    Returns
    -------
    str
        Merged JSON payload holding each hub's captured event documents.

    Raises
    ------
    PafScrapeError
        If the sportsbook cannot be opened or no hub requests a listing.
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
    Visit every discoverable sport hub and collect the listings it requests.

    Parameters
    ----------
    context : BrowserContext
        Browser context the capture page is created in.
    url : str
        PAF sportsbook URL to discover the sport navigation from.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    str
        Merged JSON payload holding each hub's captured event documents.

    Raises
    ------
    PafScrapeError
        If the sportsbook cannot be opened or no hub requests a listing.
    """
    page = context.new_page()
    page.set_default_timeout(timeout_ms)
    try:
        _open_landing(page, url, timeout_ms)
        slugs = _await_sport_slugs(page)
        if not slugs:
            raise PafScrapeError("No public sport hubs were discovered")
        sports = _collect_sports(page, slugs, url, timeout_ms)
    finally:
        page.close()
    if not sports:
        raise PafScrapeError("No sport hub returned a listing")
    return json.dumps({SPORTS_KEY: sports}, ensure_ascii=False)


def _open_landing(page: Page, url: str, timeout_ms: int) -> None:
    """
    Open the sportsbook entry page and let its navigation render.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    url : str
        PAF sportsbook URL to open.
    timeout_ms : int
        Maximum wait in milliseconds for navigation.

    Raises
    ------
    PafScrapeError
        If the sportsbook cannot be opened.
    """
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    except PlaywrightError as exc:
        raise PafScrapeError(f"Could not open the PAF sportsbook {url}: {exc}") from exc
    page.wait_for_timeout(LANDING_SETTLE_MS)


def _await_sport_slugs(page: Page) -> list[str]:
    """
    Read the sport navigation once it has stopped growing.

    Parameters
    ----------
    page : Page
        Page rendering the sport navigation.

    Returns
    -------
    list[str]
        Provider sport slugs, empty when no navigation rendered in time.
    """
    slugs = _sport_slugs(page)
    waited = 0
    while waited < NAVIGATION_TIMEOUT_MS:
        page.wait_for_timeout(NAVIGATION_POLL_MS)
        waited += NAVIGATION_POLL_MS
        previous, slugs = slugs, _sport_slugs(page)
        if slugs and slugs == previous:
            break
    return slugs


def _sport_slugs(page: Page) -> list[str]:
    """
    Read the public sport hubs of the rendered navigation.

    Parameters
    ----------
    page : Page
        Page holding the rendered sport navigation.

    Returns
    -------
    list[str]
        Provider sport slugs in navigation order, without duplicates.

    Note
    ----
    The provider files some sports under more than one label, so hubs are keyed
    by their route slug rather than by their translated name.
    """
    hrefs = page.locator("a").evaluate_all(
        "elements => elements.map(element => element.href).filter(Boolean)"
    )
    slugs: list[str] = []
    for href in hrefs:
        match = SPORT_LINK_PATTERN.search(href)
        if match and match.group("sport") not in slugs:
            slugs.append(match.group("sport"))
    return slugs


def _collect_sports(
    page: Page,
    slugs: list[str],
    url: str,
    timeout_ms: int,
) -> dict[str, list[dict]]:
    """
    Capture each sport hub's listing events.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    slugs : list[str]
        Provider sport slugs to visit.
    url : str
        PAF sportsbook URL the hub routes are appended to.
    timeout_ms : int
        Maximum wait in milliseconds for navigation.

    Returns
    -------
    dict[str, list[dict]]
        Captured listing events keyed by provider sport slug.

    Note
    ----
    A hub can be unavailable or offer no events at all; such a hub is skipped
    so the remaining sports are still captured.
    """
    sports: dict[str, list[dict]] = {}
    for slug in slugs:
        events = _hub_events(page, slug, url, timeout_ms)
        if events:
            sports[slug] = events
    return sports


def _hub_events(page: Page, slug: str, url: str, timeout_ms: int) -> list[dict]:
    """
    Capture the listing events one sport hub requests.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    slug : str
        Provider sport slug to visit.
    url : str
        PAF sportsbook URL the hub route is appended to.
    timeout_ms : int
        Maximum wait in milliseconds for navigation.

    Returns
    -------
    list[dict]
        Captured listing events, or an empty list when the hub requests no
        listing or returns one that cannot be read.
    """
    documents: list[dict] = []
    listener = _record_listings(documents, slug)
    page.on("response", listener)
    try:
        _visit_hub(page, slug, url, timeout_ms)
    finally:
        page.remove_listener("response", listener)
    return _listing_events(documents)


def _listing_events(documents: list[dict]) -> list[dict]:
    """
    Flatten the listing documents of one hub into their captured events.

    Parameters
    ----------
    documents : list[dict]
        Decoded listing documents of one sport hub.

    Returns
    -------
    list[dict]
        Event entries of every document, in capture order.
    """
    return [
        entry
        for document in documents
        for entry in document.get("events") or []
    ]


def _visit_hub(page: Page, slug: str, url: str, timeout_ms: int) -> None:
    """
    Open a sport hub and wait for the listings it requests.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    slug : str
        Provider sport slug to visit.
    url : str
        PAF sportsbook URL the hub route is appended to.
    timeout_ms : int
        Maximum wait in milliseconds for navigation.

    Note
    ----
    A hub that serves no events never requests a listing, so a missing response
    is a normal outcome rather than an error.
    """
    try:
        expectation = page.expect_response(
            _listing_predicate(slug),
            timeout=HUB_RESPONSE_TIMEOUT_MS,
        )
        with expectation:
            route = f"{url}{SPORT_ROUTE_PREFIX}{slug}"
            page.goto(route, wait_until="commit", timeout=timeout_ms)
    except PlaywrightError:
        return
    page.wait_for_timeout(HUB_SETTLE_MS)


def _listing_predicate(slug: str) -> Callable[[Any], bool]:
    """
    Build the response matcher of one sport hub's listing.

    Parameters
    ----------
    slug : str
        Provider sport slug the hub was opened for.

    Returns
    -------
    Callable[[Any], bool]
        Matcher suitable for a Playwright response expectation.

    Note
    ----
    The slug is part of the request path, so a late response of the previous hub
    can never be recorded as this hub's listing.
    """

    def predicate(response: Any) -> bool:
        """
        Report whether a response is this hub's listing.

        Parameters
        ----------
        response : Any
            Playwright response the page produced.

        Returns
        -------
        bool
            True when the response is a listing of the expected hub.
        """
        return _is_listing(response.url, slug)

    return predicate


def _record_listings(documents: list[dict], slug: str) -> Callable[[Any], None]:
    """
    Build a response listener that keeps every listing of one hub.

    Parameters
    ----------
    documents : list[dict]
        Mutable list the listener appends decoded documents to.
    slug : str
        Provider sport slug the hub was opened for.

    Returns
    -------
    Callable[[Any], None]
        Listener suitable for a Playwright response event.

    Note
    ----
    A hub can publish its headline competition in a second document, so all of
    its listings are kept and the parser deduplicates the events they share.
    """
    seen: set[str] = set()

    def listener(response: Any) -> None:
        """
        Keep one hub listing per request URL.

        Parameters
        ----------
        response : Any
            Playwright response the page produced.
        """
        if not _is_listing(response.url, slug) or response.url in seen:
            return
        seen.add(response.url)
        document = _read_document(response)
        if document is not None:
            documents.append(document)

    return listener


def _is_listing(url: str, slug: str) -> bool:
    """
    Report whether a response URL is one sport hub's listing.

    Parameters
    ----------
    url : str
        Response URL to inspect.
    slug : str
        Provider sport slug the hub was opened for.

    Returns
    -------
    bool
        True when the URL is a listing of the expected hub.
    """
    return f"{LISTING_PATH_MARKER}{slug}/" in url and LISTING_FILE_NAME in url


def _read_document(response: Any) -> dict | None:
    """
    Decode a captured listing response into its document.

    Parameters
    ----------
    response : Any
        Playwright response the page produced.

    Returns
    -------
    dict or None
        Decoded listing document, or None when the body is absent or is not a
        JSON object.
    """
    try:
        body = response.text()
    except Exception:  # noqa: BLE001 - a body can be gone once the page moved on
        return None
    try:
        document = json.loads(body)
    except json.JSONDecodeError:
        return None
    return document if isinstance(document, dict) else None

