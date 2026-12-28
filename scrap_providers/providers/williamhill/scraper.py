"""Read-only Playwright capture of William Hill's public pre-match coupons.

William Hill serves its sportsbook as a single-page application whose coupon
prices arrive as one JSON document per sport from the provider's own endpoint.
The application requests that document for the sport of the coupon it is
showing, so the capture reproduces the app's own navigation: it opens the
football coupon, learns from the app's own sidebar navigation which sport
coupons the provider currently offers, and opens each of those coupons while
recording the documents the app itself asks for rather than composing requests
of its own.

One document only covers a page of one day, so a coupon is scrolled until the
app has requested every page, and every further day the provider reports events
for is opened through the coupon's own day route.

Only the first coupon is loaded as a page. The others are shown inside the
running application, and one is loaded in full only when the application does
not confirm that it requested that coupon's own documents to the last page.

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

from ...common_functions.browser import IMAGE_FREE_ARGUMENTS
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

# What: Maximum wait for the running app to request another coupon's document.
# Business rule: The running app asks within a second, and a coupon it does not
# ask for is loaded in full, so a long wait would only delay that load.
# Units: Milliseconds.
IN_APP_WAIT_MS = 6_000

# What: JavaScript function that opens an address inside the running application.
# Business rule: The application listens to address changes, exactly as it does
# for the browser's own back and forward buttons.
# Format: JavaScript arrow function taking a sportsbook address.
OPEN_IN_APP_SCRIPT = """
(address) => {
    history.pushState({}, '', address);
    dispatchEvent(new PopStateEvent('popstate', { state: {} }));
}
"""

# What: Step of the wait for a coupon's matches document.
# Business rule: Polling lets the walk leave a coupon as soon as its document
# arrives instead of sleeping a fixed settle time per sport.
# Units: Milliseconds.
COUPON_POLL_MS = 100

# What: Provider day code to the day segment of a coupon route.
# Business rule: The provider reports which days hold events by code while its
# coupon routes name the day in Spanish.
# Format: Dict of lowercase provider day code to lowercase route segment.
DAY_ROUTE_SEGMENTS = {
    "mon": "lunes",
    "tue": "martes",
    "wed": "miercoles",
    "thu": "jueves",
    "fri": "viernes",
    "sat": "sabado",
    "sun": "domingo",
    "future": "futuro",
}

# What: Sport route segments that never price a two-participant result.
# Business rule: Racing, golf, politics, and television specials only sell
# outrights, so their coupons hold no quote and are not opened.
# Format: Frozenset of percent-decoded lowercase route segments.
OUTRIGHT_SPORT_SEGMENTS = frozenset(
    {"automovilismo", "ciclismo", "golf", "politics", "tv-specials"}
)

# What: Pattern of the day segment of a coupon route.
# Business rule: The other days of a coupon differ from the open route only in
# this segment.
# Format: Regular expression whose first group precedes the day.
DAY_SEGMENT_PATTERN = re.compile(r"(/partidos/competicion/)[^/?#]+")

# What: Pattern reading the requested day out of a matches request.
# Business rule: The app moves on by itself when a day is empty, so the day a
# document covers is only known from its request.
# Format: Regular expression whose first group is the provider day code.
REQUEST_DAY_PATTERN = re.compile(r"[?&]day=(?P<day>[a-z]+)")

# What: Distance scrolled to make a coupon request its next page.
# Business rule: The app requests a further page once the end of the rendered
# coupon is reached.
# Units: CSS pixels.
PAGE_SCROLL_PX = 20_000

# What: Greatest number of scrolls without a new page that end a coupon.
# Business rule: A page that never arrives must not stall the walk.
# Units: Count of scrolls.
PAGE_SCROLLS = 30

# What: Number of polls a scroll is given to bring the next page.
# Business rule: The end of a coupon can still be rendering when it is scrolled
# to, so the scroll is repeated when no page follows it.
# Units: Count of polls.
SCROLL_POLLS = 5

# What: Number of polls an empty coupon is given to move on to its next day.
# Business rule: The app leaves a day without events by itself shortly after its
# empty document arrives.
# Units: Count of polls.
EMPTY_DAY_POLLS = 60

# What: Distance scrolled back before the end of a coupon is reached again.
# Business rule: The app only notices the end of a coupon when it comes into
# view, so a scroll that is already at the end would not request a page.
# Units: CSS pixels.
SCROLL_BACK_PX = -1_500

# What: Number of times one coupon route is opened before it is skipped.
# Business rule: A load can fail once and still answer on the next attempt.
# Units: Count of attempts.
ROUTE_ATTEMPTS = 2

# What: Time a coupon is given to react to a scroll back.
# Business rule: Two scrolls sent together would cancel out unnoticed.
# Units: Milliseconds.
SCROLL_BACK_SETTLE_MS = 150

# What: Greatest number of pages read from one day of a coupon.
# Business rule: Bounds a coupon that keeps reporting further pages.
# Units: Count of pages.
MAX_DAY_PAGES = 30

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
        self._visited_sports: set[str] = set()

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
        Capture every day a sport coupon publishes events for.

        Parameters
        ----------
        url : str
            Coupon route to open.

        Note
        ----
        A route can be unavailable, time out, or offer no priced event; such a
        coupon is skipped so the remaining sports are still captured.
        """
        documents = self._capture_day(url)
        landing_url = self.page.url
        sport_id = _requested_sport(documents[-1]["url"]) if documents else ""
        for day in _remaining_days(documents):
            self._capture_day(_day_url(landing_url, day), sport_id, day)
        self._visited_sports.add(sport_id)

    def _capture_day(self, url: str, sport_id: str = "", day: str = "") -> list[dict[str, Any]]:
        """
        Capture the documents one coupon route requests.

        Parameters
        ----------
        url : str
            Coupon route to open.
        sport_id : str
            Provider sport id the route belongs to, empty when not known yet.
        day : str
            Provider day code the route names, empty for a landing route.

        Returns
        -------
        list[dict[str, Any]]
            Captured responses, each holding its document and request URL.

        Note
        ----
        A route that requested nothing is opened again, because one failed load
        would otherwise lose a whole day of a sport.
        """
        responses = self._show_documents(url, sport_id, day)
        for _ in range(ROUTE_ATTEMPTS):
            responses = responses or self._request_documents(url)
        for response in responses:
            entry = _sport_entry(response, url)
            if entry is not None:
                self.sports.append(entry)
        return responses

    def _show_documents(self, url: str, sport_id: str, day: str) -> list[dict[str, Any]]:
        """
        Show one coupon route inside the running application.

        Parameters
        ----------
        url : str
            Coupon route to show.
        sport_id : str
            Provider sport id the route belongs to, empty when not known yet.
        day : str
            Provider day code the route names, empty for a landing route.

        Returns
        -------
        list[dict[str, Any]]
            Captured responses in arrival order, empty when the coupon has to be
            loaded in full.

        Note
        ----
        Nothing is shown before the landing coupon has loaded the application.
        """
        if not self.sports:
            return []
        responses: list[dict[str, Any]] = []
        listener = _record_matches(responses)
        self.page.on("response", listener)
        try:
            self.page.evaluate(OPEN_IN_APP_SCRIPT, url)
            _settle(self.page, responses, IN_APP_WAIT_MS)
            _load_every_page(self.page, responses)
        except PlaywrightError:
            return []
        finally:
            self.page.remove_listener("response", listener)
        if _has_more(responses) or not self._is_own_coupon(responses, sport_id, day):
            return []
        return responses

    def _is_own_coupon(
        self, responses: list[dict[str, Any]], sport_id: str, day: str
    ) -> bool:
        """
        Report whether every document belongs to the coupon that was shown.

        Parameters
        ----------
        responses : list[dict[str, Any]]
            Responses captured while the coupon was shown.
        sport_id : str
            Provider sport id the route belongs to, empty when not known yet.
        day : str
            Provider day code the route names, empty for a landing route.

        Returns
        -------
        bool
            True when all documents name one sport, which is the given one or one
            the walk has not visited, and the given day if there is one.
        """
        sports = {_requested_sport(response["url"]) for response in responses}
        days = {_requested_day(response["url"]) for response in responses}
        if day:
            return sports == {sport_id} and days == {day}
        return len(sports) == 1 and not sports & (self._visited_sports | {""})

    def _request_documents(self, url: str) -> list[dict[str, Any]]:
        """
        Open one coupon route and keep every matches document it requests.

        Parameters
        ----------
        url : str
            Coupon route to open.

        Returns
        -------
        list[dict[str, Any]]
            Captured responses in arrival order, empty when the coupon
            requested none.

        Note
        ----
        The listeners are removed once the coupon has settled, so a later coupon
        cannot add to the documents this one produced.
        """
        responses: list[dict[str, Any]] = []
        listeners = (_record_matches(responses), _record_navigation(self.navigation))
        for listener in listeners:
            self.page.on("response", listener)
        try:
            self.page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
            _settle(self.page, responses, COUPON_WAIT_MS)
            _load_every_page(self.page, responses)
        except PlaywrightError:
            return responses
        finally:
            for listener in listeners:
                self.page.remove_listener("response", listener)
        return responses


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
        browser = playwright.chromium.launch(headless=headless, args=IMAGE_FREE_ARGUMENTS)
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


def _record_matches(responses: list[dict[str, Any]]) -> Callable[[Any], None]:
    """
    Build a response listener that keeps every matches document.

    Parameters
    ----------
    responses : list[dict[str, Any]]
        Mutable list the listener appends each document and its URL to.

    Returns
    -------
    Callable[[Any], None]
        Listener suitable for a Playwright response event.

    Note
    ----
    Every document is kept because each one covers a single page of the coupon.
    """

    def listener(response: Any) -> None:
        """
        Keep one matches document the coupon requests.

        Parameters
        ----------
        response : Any
            Playwright response the page produced.
        """
        if MATCHES_PATH not in response.url or CONFIGURATION_MARKER in response.url:
            return
        try:
            document = _decode_document(response.body().decode("utf-8"))
        except Exception:  # noqa: BLE001 - a body can expire before it is read
            return
        if document is not None:
            responses.append({"url": response.url, "document": document})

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


def _settle(page: Page, responses: list[dict[str, Any]], wait_ms: int) -> None:
    """
    Wait until a coupon requests a matches document that holds events.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    responses : list[dict[str, Any]]
        Mutable list the matches listener appends the documents to.
    wait_ms : int
        Maximum wait in milliseconds for the document.

    Note
    ----
    A coupon that routes to outrights never requests a matches document, so its
    wait ends as soon as that route is recognised. A coupon without events today
    moves on to its next day by itself, so an empty document only ends the wait
    after a short grace, or at once when its calendar holds no event on any day.
    """
    waited = 0
    empty_polls = 0
    while waited < wait_ms:
        page.wait_for_timeout(COUPON_POLL_MS)
        waited += COUPON_POLL_MS
        if _is_outrights_coupon(page.url):
            return
        if responses and responses[-1]["document"].get(COMPETITIONS_KEY):
            return
        if responses and _states_no_events(responses[-1]["document"]):
            return
        empty_polls += bool(responses)
        if empty_polls >= EMPTY_DAY_POLLS:
            return


def _states_no_events(document: dict[str, Any]) -> bool:
    """
    Report whether a document states that its sport has no event on any day.

    Parameters
    ----------
    document : dict[str, Any]
        Captured matches document.

    Returns
    -------
    bool
        True when the document lists no competition and its day calendar counts
        zero events on every day. A missing calendar or count states nothing.
    """
    calendar = document.get("availableDays")
    if not calendar or document.get(COMPETITIONS_KEY):
        return False
    return all(entry.get("events") == 0 for entry in calendar)


def _load_every_page(page: Page, responses: list[dict[str, Any]]) -> None:
    """
    Scroll a coupon until the app has requested its last page.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    responses : list[dict[str, Any]]
        Mutable list the matches listener appends the documents to.
    """
    page.mouse.move(COUPON_VIEWPORT_SIZE["width"] // 2, COUPON_VIEWPORT_SIZE["height"] // 2)
    while _has_more(responses) and len(responses) < MAX_DAY_PAGES:
        if not _load_next_page(page, responses):
            return


def _has_more(responses: list[dict[str, Any]]) -> bool:
    """
    Report whether the provider announced a further page of the coupon.

    Parameters
    ----------
    responses : list[dict[str, Any]]
        Captured responses in arrival order.

    Returns
    -------
    bool
        True when the last captured document is not the last page.
    """
    return bool(responses) and bool(responses[-1]["document"].get("hasMore"))


def _load_next_page(page: Page, responses: list[dict[str, Any]]) -> bool:
    """
    Scroll a coupon until one further document arrives.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    responses : list[dict[str, Any]]
        Mutable list the matches listener appends the documents to.

    Returns
    -------
    bool
        True when the app requested a further document.
    """
    known = len(responses)
    for _ in range(PAGE_SCROLLS):
        page.mouse.wheel(0, SCROLL_BACK_PX)
        page.wait_for_timeout(SCROLL_BACK_SETTLE_MS)
        page.mouse.wheel(0, PAGE_SCROLL_PX)
        for _ in range(SCROLL_POLLS):
            page.wait_for_timeout(COUPON_POLL_MS)
            if len(responses) > known:
                return True
    return False


def _remaining_days(responses: list[dict[str, Any]]) -> list[str]:
    """
    List the days a coupon holds events for that were not captured yet.

    Parameters
    ----------
    responses : list[dict[str, Any]]
        Responses captured from the sport's landing route.

    Returns
    -------
    list[str]
        Provider day codes in calendar order, the future last.

    Note
    ----
    A sport without a day calendar sells outrights, so it has no further day.
    The calendar also lists the current weekday, its earliest date, which is the
    day the landing route already covers.
    """
    if not responses:
        return []
    calendar = responses[-1]["document"].get("availableDays")
    if not calendar:
        return []
    today = min(str(entry.get("date")) for entry in calendar)
    days = [
        entry.get("day")
        for entry in calendar
        if entry.get("events") and str(entry.get("date")) != today
    ]
    captured = {_requested_day(response["url"]) for response in responses}
    return [
        day
        for day in dict.fromkeys(days)
        if day in DAY_ROUTE_SEGMENTS and day not in captured
    ]


def _requested_day(url: str) -> str:
    """
    Read the day a matches request asked for.

    Parameters
    ----------
    url : str
        URL of the captured matches request.

    Returns
    -------
    str
        Provider day code, or an empty string when the request names none.
    """
    match = REQUEST_DAY_PATTERN.search(url)
    return match.group("day") if match else ""


def _requested_sport(url: str) -> str:
    """
    Read the sport a matches request asked for.

    Parameters
    ----------
    url : str
        URL of the captured matches request.

    Returns
    -------
    str
        Provider sport id, or an empty string when the request names none.
    """
    match = SPORT_ID_PATTERN.search(url)
    return match.group("sport_id") if match else ""


def _day_url(url: str, day: str) -> str:
    """
    Build the coupon route of another day.

    Parameters
    ----------
    url : str
        Coupon route the app opened for the sport.
    day : str
        Provider day code.

    Returns
    -------
    str
        The same coupon route naming the requested day.
    """
    return DAY_SEGMENT_PATTERN.sub(rf"\g<1>{DAY_ROUTE_SEGMENTS[day]}", url)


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


def _sport_entry(response: dict[str, Any], url: str) -> dict[str, Any] | None:
    """
    Build the capture entry of one matches document.

    Parameters
    ----------
    response : dict[str, Any]
        Captured response holding the document and its request URL.
    url : str
        Coupon route the document was captured from.

    Returns
    -------
    dict[str, Any] or None
        Capture entry holding the sport id, coupon URL, and provider document,
        or None when the document priced no competition.
    """
    match = SPORT_ID_PATTERN.search(response["url"])
    document = response["document"]
    if match is None or not document.get(COMPETITIONS_KEY):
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
        The announced routes of every other sport that can price a match, in
        the order given.
    """
    skipped = OUTRIGHT_SPORT_SEGMENTS | {_sport_segment(url)}
    return [route for route in routes if _sport_segment(route) not in skipped]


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

