"""Read-only Playwright capture of William Hill's public pre-match coupons.

William Hill serves its sportsbook as a single-page application whose coupon
prices arrive as one JSON document per sport from the provider's own endpoint.
The application requests that document for the sport of the coupon it is
showing, so the capture reproduces the app's own navigation: it opens the
football coupon, learns from the app's own sidebar navigation which sport
coupons the provider currently offers, and opens each of those coupons while
recording the documents the app itself asks for rather than composing requests
of its own.

Capturing stops at the JSON checkpoint: the documents of every coupon are
written verbatim, and parsing plus storage are a later step that reads the file
this module returns.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlsplit

from playwright.sync_api import BrowserContext, Page
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from ...common_functions.constants import DEFAULT_TIMEOUT_MS, USER_AGENT
from .errors import WilliamhillError
from .storage import save_raw_json

# What: William Hill public pre-match football coupon.
# Use case: Default navigation target for live captures; the sport routes of the
# walk are discovered from the sidebar navigation this coupon renders.
# Format: Absolute HTTPS URL.
#
# The coupon's own default market filter publishes the Spanish two-goal-advantage
# promotion, so the target selects the provider's combined filter, which
# publishes that promotion beside the plain full-match result market the parser
# reads.
DEFAULT_URL = (
    "https://sports.williamhill.es/betting/es-es/f%C3%BAtbol/partidos/competicion/"
    "hoy/ganador-del-partido-2-goles-de-ventaja-ganador-del-partido"
)

# What: Path of the provider endpoint serving the events and markets of a sport.
# Business rule: Only this endpoint publishes the priced event documents the
# parser reads, so no other traffic is retained.
# Format: Absolute path fragment.
MATCHES_PATH = "/data/ngs/matches-competitions/matches/"

# What: Path fragment marking the market configuration of that endpoint.
# Business rule: The configuration document declares market types rather than
# prices, so it is not the document the parser reads.
# Format: Absolute path fragment.
CONFIGURATION_MARKER = "/configuration"

# What: Path of the endpoint listing the sports the sidebar offers.
# Business rule: The walk only visits sports the provider itself announces, so
# no coupon route is guessed.
# Format: Absolute path fragment.
NAVIGATION_PATH = "/data/snu01/es-es/desktop-sidebar-navigation-menu"

# What: Field naming a route inside the sidebar navigation payload.
# Business rule: The provider's own menu is the only source of coupon routes the
# walk uses.
# Format: Lowercase object key.
NAVIGATION_URL_FIELD = "url"

# What: Pattern of a sport coupon route.
# Business rule: A sport route is a sportsbook path naming one sport and nothing
# below it, which skips the market, competition, and promotion routes.
# Format: Regular expression matched against an absolute URL.
SPORT_ROUTE_PATTERN = re.compile(
    r"^https?://sports\.williamhill\.es/betting/es-es/[^/?#]+/?$"
)

# What: Pattern reading the provider sport id out of a matches request.
# Business rule: The sport of a captured document is only known from the request
# the app issued, so it is read from that request's URL.
# Format: Regular expression whose first group is the provider sport id.
SPORT_ID_PATTERN = re.compile(r"/matches/es-es/(?P<sport_id>[A-Z0-9_]+)/?")

# What: Path fragment of a coupon route that lists matches.
# Business rule: A coupon that lists matches routes below this fragment, which
# is how a coupon still worth waiting for is told apart from an outrights one.
# Format: Absolute path fragment.
MATCHES_ROUTE_MARKER = "/partidos"

# What: Path fragment of a coupon route that lists outrights instead of matches.
# Business rule: Sports such as motorsport publish no match coupon, so waiting
# for a matches document that will never arrive is cut short.
# Format: Absolute path fragment, compared after percent-decoding.
OUTRIGHTS_ROUTE_MARKER = "/competiciones"

# What: Maximum wait for a coupon to request its own matches document.
# Business rule: The app asks for the document right after the coupon renders,
# and waiting the whole navigation budget for a coupon that offers nothing would
# cost minutes across the sport walk.
# Units: Milliseconds.
COUPON_WAIT_MS = 20_000

# What: Step of the wait for a coupon's matches document.
# Business rule: Polling lets the walk leave a coupon as soon as its document
# arrives instead of sleeping a fixed settle time per sport.
# Units: Milliseconds.
COUPON_POLL_MS = 500

# What: Locale and timezone asked of the captured browser.
# Business rule: Coupon labels and kickoff rendering must match the Spanish
# market the quotes describe.
# Format: Dict of Playwright browser-context options.
COUPON_CONTEXT_SETTINGS = {"locale": "es-ES", "timezone_id": "Europe/Madrid"}

# What: Viewport asked of the captured browser.
# Business rule: The coupon renders its navigation only at a desktop width.
# Format: Dict with the pixel width and height of the page.
COUPON_VIEWPORT_SIZE = {"width": 1440, "height": 1400}

# What: Key of a capture holding the documents of the sports it walked.
# Business rule: The parser reads this key, and the list preserves the order the
# coupons were visited in.
# Format: Lowercase object key.
SPORTS_SECTION = "sports"

# What: Field naming the provider sport a captured document belongs to.
# Business rule: The result market of a sport is only recognised together with
# the sport it was captured for.
# Format: Lowercase camel-case object key.
SPORT_ID_FIELD = "sportId"

# What: Field holding the coupon URL a document was captured from.
# Business rule: Records which route produced the document, so a capture stays
# auditable without re-running the walk.
# Format: Lowercase camel-case object key.
COUPON_URL_FIELD = "couponUrl"

# What: Field holding the provider's own payload of one sport.
# Business rule: The provider document is stored verbatim, so parsing replays
# the provider's data rather than a re-rendered page.
# Format: Lowercase object key.
DOCUMENT_FIELD = "document"

# What: Key holding the competitions of a provider sport document.
# Business rule: A coupon that returned no competition carries no price and is
# left out of the capture.
# Format: Lowercase object key.
COMPETITIONS_KEY = "competitions"


class WilliamhillScrapeError(WilliamhillError):
    """A live capture failed or returned no trustworthy payload."""


class _CouponWalk:
    """
    One live capture while the public sport coupons are walked.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    url : str
        Coupon URL the walk starts from.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    """

    def __init__(self, page: Page, url: str, timeout_ms: int) -> None:
        self.page = page
        self.url = url
        self.timeout_ms = timeout_ms
        self.sports: list[dict[str, Any]] = []
        self.navigation: dict[str, Any] = {}

    def walk(self) -> None:
        """
        Capture the landing coupon and every other sport coupon it announces.

        Raises
        ------
        WilliamhillScrapeError
            If the landing coupon cannot be opened.
        """
        self._capture_coupon(self.url)
        if not self.sports:
            raise WilliamhillScrapeError(
                f"Could not capture a matches document from {self.url}"
            )
        for route in _other_routes(_sport_routes(self.navigation), self.url):
            self._capture_coupon(route)

    def payload(self) -> str:
        """
        Render the captured documents as the JSON text to store.

        Returns
        -------
        str
            JSON capture holding one entry per sport coupon that priced events.
        """
        return json.dumps({SPORTS_SECTION: self.sports}, ensure_ascii=False)

    def _capture_coupon(self, url: str) -> None:
        """
        Capture the matches document one coupon requests.

        Parameters
        ----------
        url : str
            Coupon route to open.

        Note
        ----
        A route can be unavailable, time out, or offer no priced event; such a
        coupon is skipped so the remaining sports are still captured.
        """
        holder = self._request_document(url)
        entry = _sport_entry(holder, url)
        if entry is not None:
            self.sports.append(entry)

    def _request_document(self, url: str) -> dict[str, Any]:
        """
        Open one coupon and keep the matches document it requests.

        Parameters
        ----------
        url : str
            Coupon route to open.

        Returns
        -------
        dict[str, Any]
            Mutable mapping holding the captured document body and request URL,
            empty when the coupon requested none.

        Note
        ----
        The listeners are removed once the coupon has settled, so a later coupon
        cannot overwrite the document this one produced.
        """
        holder: dict[str, Any] = {}
        listeners = (_record_matches(holder), _record_navigation(self.navigation))
        for listener in listeners:
            self.page.on("response", listener)
        try:
            self.page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
            _settle(self.page, holder)
        except PlaywrightError:
            return holder
        finally:
            for listener in listeners:
                self.page.remove_listener("response", listener)
        return holder


def scrape_williamhill(
    *,
    data_dir: Path,
    headless: bool = True,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str = DEFAULT_URL,
) -> tuple[Path, str]:
    """
    Capture public William Hill sport coupons and save the raw payload.

    Parameters
    ----------
    data_dir : Path
        Root directory for raw captures.
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        William Hill coupon URL to discover the sport navigation from.

    Returns
    -------
    tuple[Path, str]
        Saved raw payload path and the URL the capture started from.

    Raises
    ------
    WilliamhillScrapeError
        If the landing coupon cannot be opened or no sport yields a usable
        payload.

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
    Render every public sport coupon and merge the documents they request.

    Parameters
    ----------
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        William Hill coupon URL to discover the sport navigation from.

    Returns
    -------
    str
        Merged JSON payload holding each sport's captured event documents.

    Raises
    ------
    WilliamhillScrapeError
        If the landing coupon cannot be opened or no sport requests events.
    """
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless)
        try:
            context = browser.new_context(
                user_agent=USER_AGENT,
                viewport=COUPON_VIEWPORT_SIZE,
                **COUPON_CONTEXT_SETTINGS,
            )
            return _walk_coupons(context, url, timeout_ms)
        finally:
            browser.close()


def _walk_coupons(context: BrowserContext, url: str, timeout_ms: int) -> str:
    """
    Visit every discoverable sport coupon and collect its matches document.

    Parameters
    ----------
    context : BrowserContext
        Browser context the capture page is created in.
    url : str
        William Hill coupon URL to discover the sport navigation from.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    str
        Merged JSON payload holding each sport's captured event documents.

    Raises
    ------
    WilliamhillScrapeError
        If the landing coupon cannot be opened or no sport requests events.
    """
    page = context.new_page()
    page.set_default_timeout(timeout_ms)
    try:
        walk = _CouponWalk(page, url, timeout_ms)
        walk.walk()
        return walk.payload()
    finally:
        page.close()


def _record_matches(holder: dict[str, Any]) -> Callable[[Any], None]:
    """
    Build a response listener that keeps the first matches document.

    Parameters
    ----------
    holder : dict[str, Any]
        Mutable mapping the listener stores the document and its URL in.

    Returns
    -------
    Callable[[Any], None]
        Listener suitable for a Playwright response event.

    Note
    ----
    Only the first document per coupon is kept: a coupon refreshes its prices,
    and a later refresh would describe the same events.
    """

    def listener(response: Any) -> None:
        """
        Keep the first matches document the coupon requests.

        Parameters
        ----------
        response : Any
            Playwright response the page produced.
        """
        if MATCHES_PATH not in response.url or CONFIGURATION_MARKER in response.url:
            return
        if "body" in holder:
            return
        try:
            holder["body"] = response.body().decode("utf-8")
        except Exception:
            return
        holder["url"] = response.url

    return listener


def _record_navigation(holder: dict[str, Any]) -> Callable[[Any], None]:
    """
    Build a response listener that keeps the sidebar navigation payload.

    Parameters
    ----------
    holder : dict[str, Any]
        Mutable mapping the listener stores the payload in.

    Returns
    -------
    Callable[[Any], None]
        Listener suitable for a Playwright response event.

    Note
    ----
    The navigation payload is captured once, because every coupon of the walk
    requests the same menu.
    """

    def listener(response: Any) -> None:
        """
        Keep the first sidebar navigation payload the page requests.

        Parameters
        ----------
        response : Any
            Playwright response the page produced.
        """
        if NAVIGATION_PATH not in response.url or holder:
            return
        try:
            holder.update(json.loads(response.body().decode("utf-8")))
        except Exception:
            return

    return listener


def _settle(page: Page, holder: dict[str, Any]) -> None:
    """
    Wait until a coupon requests its matches document.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    holder : dict[str, Any]
        Mutable mapping the matches listener stores the document in.

    Note
    ----
    A coupon that routes to outrights never requests a matches document, so its
    wait ends as soon as that route is recognised.
    """
    waited = 0
    while "body" not in holder and waited < COUPON_WAIT_MS:
        page.wait_for_timeout(COUPON_POLL_MS)
        waited += COUPON_POLL_MS
        if _is_outrights_coupon(page.url):
            return


def _is_outrights_coupon(url: str) -> bool:
    """
    Report whether a coupon routed to outrights instead of matches.

    Parameters
    ----------
    url : str
        Current URL of the captured page.

    Returns
    -------
    bool
        True when the route names an outrights listing rather than a matches
        listing.
    """
    path = unquote(url)
    return MATCHES_ROUTE_MARKER not in path and OUTRIGHTS_ROUTE_MARKER in path


def _sport_entry(holder: dict[str, Any], url: str) -> dict[str, Any] | None:
    """
    Build the capture entry of one coupon.

    Parameters
    ----------
    holder : dict[str, Any]
        Mutable mapping the matches listener stored the document in.
    url : str
        Coupon route the document was captured from.

    Returns
    -------
    dict[str, Any] or None
        Capture entry holding the sport id, coupon URL, and provider document,
        or None when the coupon priced no competition.
    """
    body = holder.get("body")
    match = SPORT_ID_PATTERN.search(holder.get("url", ""))
    if not body or match is None:
        return None
    document = _decode_document(body)
    if not document or not document.get(COMPETITIONS_KEY):
        return None
    return {
        SPORT_ID_FIELD: match.group("sport_id"),
        COUPON_URL_FIELD: url,
        DOCUMENT_FIELD: document,
    }


def _decode_document(body: str) -> dict[str, Any] | None:
    """
    Read a captured matches document into the object it holds.

    Parameters
    ----------
    body : str
        Captured response text.

    Returns
    -------
    dict[str, Any] or None
        The captured document, or None when the body is not a JSON object.
    """
    try:
        document = json.loads(body)
    except json.JSONDecodeError:
        return None
    return document if isinstance(document, dict) else None


def _sport_routes(navigation: dict[str, Any]) -> list[str]:
    """
    Read the public sport coupon routes of the sidebar navigation.

    Parameters
    ----------
    navigation : dict[str, Any]
        Captured sidebar navigation payload.

    Returns
    -------
    list[str]
        Absolute sport coupon routes, in a stable order.
    """
    found: list[str] = []
    _collect_routes(navigation, found)
    return sorted({route for route in found if SPORT_ROUTE_PATTERN.match(route)})


def _collect_routes(node: Any, found: list[str]) -> None:
    """
    Collect every route a navigation payload declares.

    Parameters
    ----------
    node : Any
        Part of the navigation payload to walk.
    found : list[str]
        Mutable list the routes are appended to.
    """
    if isinstance(node, list):
        for item in node:
            _collect_routes(item, found)
        return
    if not isinstance(node, dict):
        return
    for key, value in node.items():
        if key == NAVIGATION_URL_FIELD and isinstance(value, str):
            found.append(value)
        else:
            _collect_routes(value, found)


def _other_routes(routes: list[str], url: str) -> list[str]:
    """
    Drop the route of the sport the walk already captured.

    Parameters
    ----------
    routes : list[str]
        Sport coupon routes announced by the provider.
    url : str
        Coupon URL the walk started from.

    Returns
    -------
    list[str]
        The announced routes of every other sport, in the order given.
    """
    default = _sport_segment(url)
    return [route for route in routes if _sport_segment(route) != default]


def _sport_segment(url: str) -> str:
    """
    Read the sport segment of a sportsbook route.

    Parameters
    ----------
    url : str
        Absolute sportsbook URL.

    Returns
    -------
    str
        Percent-decoded sport segment, or an empty string when the route names
        no sport.
    """
    parts = unquote(urlsplit(url).path).strip("/").split("/")
    return parts[2] if len(parts) > 2 else ""

