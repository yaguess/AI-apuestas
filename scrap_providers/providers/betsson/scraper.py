"""Read-only Playwright capture of Betsson's public sportsbook pages.

Betsson renders its coupon with an Angular micro front end that keeps the event
table inside shadow roots, so a plain page dump holds none of the odds. This
capture walks the public sports hub, every sport route the navigation advertises
(including the sports a walked page reveals on top of the hub's catalogue), and
every competition route those pages link to, asks each page for its pre-match
view before reading it, opens the all-leagues view to reach the competitions a
sport page does not highlight, and serializes every rendered event row with its
shadow content inlined, which is the only way the coupon reaches the raw HTML
checkpoint. Parsing and storage are a later step that reads the file this module
returns.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, NamedTuple

from playwright.sync_api import BrowserContext, Page, Response, TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from ...common_functions.browser import IMAGE_FREE_ARGUMENTS
from ...common_functions.constants import DEFAULT_TIMEOUT_MS, USER_AGENT
from .errors import BetssonError
from .parser import (
    EVENT_SELECTOR,
    GROUP_ATTRIBUTE,
    IN_PLAY_CLASS,
    SOURCE_ATTRIBUTE,
    SPORT_ATTRIBUTE,
)
from .storage import save_raw_html

# What: Betsson public site root.
# Use case: Relative routes discovered in the page are resolved against it.
# Format: Absolute HTTPS origin without a trailing slash.
BASE_URL = "https://www.betsson.es"

# What: Path prefix of every public sportsbook route.
# Use case: Sport and competition routes are discovered below this prefix, and a
# page is rebuilt from a discovered route.
# Format: Absolute path without a trailing slash.
SPORTS_PATH = "/apuestas-deportivas"

# What: Betsson public sports hub page.
# Use case: Default navigation target for live captures; it renders the sport
# catalogue and the popular pre-match events, which a competition page does not.
# Format: Absolute HTTPS URL.
DEFAULT_URL = f"{BASE_URL}{SPORTS_PATH}"

# What: CSS selector for the site's dedicated pre-match control.
# Use case: The hub and some sport pages expose a pre-match view, and the capture
# asks for it so live rows cannot crowd the event table.
# Format: CSS attribute selector.
PREMATCH_TAB_SELECTOR = '[test-id="tab.prematch"]'

# What: CSS selector for the live-and-upcoming control of the other tab set.
# Business rule: The site serves two tab sets, and this control is the one that
# restores the upcoming rows a live-only default view hides.
# Format: CSS attribute selector.
UPCOMING_TAB_SELECTOR = '[test-id="tab.liveAndUpcoming"]'

# What: CSS selector for the control that lists every competition of a sport.
# Business rule: A sport page advertises only the competitions it highlights
# until this control is activated, so the wide walk asks for it and reaches the
# rest of the sport's coupon.
# Format: CSS attribute selector.
ALL_LEAGUES_TAB_SELECTOR = '[test-id="tab.allLeagues"]'

# What: CSS selector for the link that names the event of a rendered row.
# Business rule: Betsson states the sport and competition of an event only in
# this route, so the capture reads it from there instead of guessing.
# Format: CSS attribute selector.
EVENT_LINK_SELECTOR = '[test-id="event-row.link"]'

# What: Button labels that dismiss the cookie notice.
# Business rule: The notice covers the coupon until it is dismissed, so every
# captured page is cleared of it before its coupon is read.
# Format: Ordered tuple of exact Spanish notice-control labels.
CONSENT_BUTTON_LABELS = (
    "Aceptar todas las cookies",
    "Rechazarlas todas",
    "Permitirlas todas",
)

# What: Locale asked of the captured browser.
# Business rule: Betsson labels its markets and kickoff times for the Spanish
# market, and the quotes must describe that same rendering.
# Format: BCP 47 language tag.
SITE_LOCALE = "es-ES"

# What: Timezone asked of the captured browser.
# Business rule: Kickoff labels are read from the page, so the browser must use
# the same civil time the provider displays.
# Format: IANA time zone identifier.
SITE_TIMEZONE = "Europe/Madrid"

# What: Rendering viewport of the captured browser.
# Business rule: Betsson hides parts of an event row at narrow widths, so the
# wide layout is asked for to keep every market of a row in the DOM.
# Format: Mapping of Playwright viewport keys to device pixels.
BROWSER_VIEWPORT = {"width": 1440, "height": 1600}

# What: Query that opens a page directly on its live-and-upcoming view.
# Business rule: Competition pages offer no other wide view, and opening it by
# address avoids rendering the coupon twice.
# Format: URL query string with its leading question mark.
UPCOMING_VIEW_QUERY = "?tab=liveAndUpcoming"

# What: Pages opened inside one running application before it is loaded afresh.
# Business rule: Loading the application takes far longer than showing one of its
# pages, so the walk moves inside it; a fresh start now and then keeps the
# memory of a long walk bounded.
# Units: Count of pages.
PAGES_PER_APPLICATION = 40

# What: Pause after asking the running application for another page.
# Business rule: The application removes the previous page's rows first, and
# reading before that would see the page being left.
# Units: Milliseconds.
IN_APP_PAUSE_MS = 300

# What: Longest wait for a page opened inside the running application.
# Business rule: Such a page normally shows its rows within three seconds; one
# that does not is loaded in full instead of being taken for an empty page.
# Units: Milliseconds.
IN_APP_TIMEOUT_MS = 10_000

# What: Part of the address the application reads its event tables from.
# Business rule: The answer states how many events a page has, which tells a page
# without events from one that has not finished loading.
# Format: URL path fragment.
EVENTS_TABLE_MARKER = "/widgets/events-table/"

# What: Timeout for clicking a single notice control.
# Business rule: An absent or covered control must not stall the whole capture.
# Units: Milliseconds.
NOTICE_CLICK_TIMEOUT_MS = 3_000

# What: Timeout for a page's event rows to finish rendering.
# Business rule: The coupon is built by a client-side app, so this bounds a page
# that genuinely has no coupon; a much longer wait would delay every route that
# is out of season.
# Units: Milliseconds.
ROW_RENDER_TIMEOUT_MS = 25_000

# What: Interval between checks that a page's rows have stopped arriving.
# Business rule: Rows arrive in batches, so the count is polled until it stops
# growing rather than read once.
# Units: Milliseconds.
RENDER_POLL_MS = 500

# What: Consecutive unchanged checks after which a page counts as rendered.
# Business rule: Rows arrive in batches, so one unchanged check at a short
# interval could be the gap between two batches rather than the end.
# Units: Count of checks.
RENDER_SETTLED_POLLS = 3

# What: Timeout for a page's competition list to finish rendering.
# Business rule: The all-leagues view builds its list in batches as well, so its
# routes are polled until they stop growing instead of being read once.
# Units: Milliseconds.
ROUTE_RENDER_TIMEOUT_MS = 20_000

# What: Pause after activating a page's pre-match or upcoming view.
# Business rule: Each activation re-renders the event table, so the next read
# needs a moment before it can see the second render.
# Units: Milliseconds.
VIEW_SWITCH_PAUSE_MS = 3_000

# What: Timeout for a re-rendered event table to settle.
# Business rule: A view switch is expected to finish quickly, so this stays
# shorter than the initial render budget.
# Units: Milliseconds.
VIEW_SETTLE_TIMEOUT_MS = 15_000

# What: Pause after each sequential navigation.
# Business rule: Keeps the walk polite towards the public site, which serves
# every page from one origin without a documented rate limit.
# Units: Milliseconds.
NAVIGATION_PAUSE_MS = 1_000

# What: Address of a page that never reached its destination.
# Use case: Skips the render wait for a competition whose load failed.
# Format: Browser-internal URL.
BLANK_PAGE_URL = "about:blank"

# What: Greatest number of sport pages walked in one capture.
# Business rule: Every sport the navigation advertises is walked, and this bound
# only stops a pathological hub from turning a capture into an endless crawl.
# Units: Count of pages.
MAX_CAPTURED_SPORTS = 120

# What: Greatest number of competition pages walked in one capture.
# Business rule: Competitions are discovered from the hub and from every sport
# page, and this bound only stops the walk growing without end.
# Units: Count of pages.
MAX_CAPTURED_COMPETITIONS = 240

# What: Sport whose competitions the hub offers as a league list.
# Business rule: The hub renders football's competitions as event groups, and
# the walk reads that sport's competition routes from the hub as well as from
# the sport page itself.
# Format: Lowercase provider route slug.
PRIMARY_SPORT_SLUG = "futbol"

# What: Number of route segments that identify a sport page.
# Format: Count of path segments below the sports prefix.
SPORT_ROUTE_DEPTH = 1

# What: Number of route segments that identify a competition page.
# Format: Count of path segments below the sports prefix.
COMPETITION_ROUTE_DEPTH = 3

# What: Route slugs that are not sports in the hub link list.
# Business rule: Sport slugs are discovered from routes, and these routes belong
# to the account, live-stream, entertainment, and promotional sections instead.
# Format: Frozen set of exact, case-sensitive route slugs.
NON_SPORT_SLUGS = frozenset(
    {
        "configuracion",
        "en-directo",
        "resultados",
        "promociones",
        "blog",
        "app",
        "casino",
        "ayuda",
        "login",
        "historial-de-apuestas",
        "super-cuota",
        "proximamente",
        "cine",
        "musica",
        "economia-y-politica",
    }
)


class CaptureTarget(NamedTuple):
    """
    One public route the capture walks.

    Parameters
    ----------
    route : str
        Sports-prefix-relative route, such as ``futbol`` or
        ``baloncesto/nba/nba``; an empty route means the hub.
    sport : str
        Provider sport slug the page belongs to, used as the sport fallback for
        a row that names no event link.

    Note
    ----
    Keeping the pair together lets one page walker serve the hub, the sport, and
    the competition stages without re-deriving the slug from the route.
    """

    route: str
    sport: str


class BetssonScrapeError(BetssonError):
    """A live capture failed or returned no trustworthy HTML."""


def scrape_betsson(
    *,
    data_dir: Path,
    headless: bool = True,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str = DEFAULT_URL,
    all_pages: bool = True,
) -> tuple[Path, str]:
    """
    Capture public Betsson sport and competition pages and save the raw HTML.

    Parameters
    ----------
    data_dir : Path
        Root directory for raw captures.
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        Betsson page URL to open.
    all_pages : bool
        Whether every discovered sport and competition page is walked instead of
        the hub alone.

    Returns
    -------
    tuple[Path, str]
        Saved raw HTML path and the URL the run was requested for.

    Raises
    ------
    BetssonScrapeError
        If the live capture cannot produce trustworthy HTML.
    """
    captured_at = datetime.now(timezone.utc)
    html = _capture_html(headless=headless, timeout_ms=timeout_ms, url=url, all_pages=all_pages)
    raw_path = save_raw_html(data_dir, html, captured_at)
    return raw_path, url


def _capture_html(*, headless: bool, timeout_ms: int, url: str, all_pages: bool) -> str:
    """
    Render the public pre-match coupon in a fresh browser.

    Parameters
    ----------
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        Betsson hub URL to discover the public routes from.
    all_pages : bool
        Whether every discovered route is walked instead of the hub alone.

    Returns
    -------
    str
        Combined captured HTML marking every captured event row.

    Raises
    ------
    BetssonScrapeError
        If no captured page renders an event row.
    """
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless, args=IMAGE_FREE_ARGUMENTS)
        try:
            context = browser.new_context(
                locale=SITE_LOCALE,
                timezone_id=SITE_TIMEZONE,
                user_agent=USER_AGENT,
                viewport=BROWSER_VIEWPORT,
            )
            groups = _capture_walk(context, url, timeout_ms, all_pages)
        finally:
            browser.close()
    if not groups:
        raise BetssonScrapeError("No event rows were rendered on any captured page")
    return _wrap_groups(groups)


def _capture_walk(
    context: BrowserContext,
    url: str,
    timeout_ms: int,
    all_pages: bool,
) -> list[str]:
    """
    Walk the hub and, when asked, every sport and competition it exposes.

    Parameters
    ----------
    context : BrowserContext
        Browser context the pages are created in.
    url : str
        Betsson hub URL to open and to read the public routes from.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    all_pages : bool
        Whether the sport and competition stages are walked as well as the hub.

    Returns
    -------
    list[str]
        One marked wrapper per captured event row.

    Note
    ----
    The hub is always read first, because its pre-match view names every sport
    and the popular pre-match events of each, including the sports whose own
    page serves a live-only table in a given session.
    """
    groups, hub_routes = _visit_page(context, CaptureTarget("", ""), url, timeout_ms)
    if not all_pages:
        return groups
    sport_groups, sport_competitions = _capture_sports(
        context, _sport_routes(hub_routes), url, timeout_ms
    )
    groups.extend(sport_groups)
    competitions = _unique(_competition_routes(hub_routes, PRIMARY_SPORT_SLUG) + sport_competitions)
    groups.extend(_capture_competitions(context, competitions, url, timeout_ms))
    return groups


def _capture_sports(
    context: BrowserContext,
    seeds: list[str],
    url: str,
    timeout_ms: int,
) -> tuple[list[str], list[str]]:
    """
    Walk every sport page the navigation advertises.

    Parameters
    ----------
    context : BrowserContext
        Browser context the pages are created in.
    seeds : list[str]
        Sport route slugs discovered so far.
    url : str
        Betsson hub URL used when a target is the hub itself.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    tuple[list[str], list[str]]
        Captured event row wrappers and every competition route the sport pages
        advertised.

    Note
    ----
    Each sport page repeats the site's whole sport navigation, so the sports it
    reveals are walked as well: a hub session that renders a partial catalogue
    still reaches the sports that session omitted. A sport that is slow or out
    of season is skipped instead of failing the capture.
    """
    groups: list[str] = []
    competitions: list[str] = []
    pending = _unique(seeds)[:MAX_CAPTURED_SPORTS]
    walk = AppWalk(context, timeout_ms)
    try:
        walk.start(url)
        for sport in pending:
            sport_groups, sport_competitions, revealed = _walk_sport(
                context, walk, sport, url, timeout_ms
            )
            groups.extend(sport_groups)
            competitions.extend(sport_competitions)
            _queue_sports(pending, revealed)
    finally:
        walk.close()
    return groups, competitions


def _walk_sport(
    context: BrowserContext,
    walk: AppWalk,
    sport: str,
    url: str,
    timeout_ms: int,
) -> tuple[list[str], list[str], list[str]]:
    """
    Read one sport page and report the routes its navigation advertises.

    Parameters
    ----------
    context : BrowserContext
        Browser context the page is created in.
    walk : AppWalk
        Running application the sport is opened in.
    sport : str
        Sport route slug to open.
    url : str
        Betsson hub URL used when a target is the hub itself.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    tuple[list[str], list[str], list[str]]
        Captured event row wrappers, the competition routes of the sport, and
        every sport route the page revealed.

    Note
    ----
    A sport the running application does not show is visited in a page of its
    own, so a slow answer never costs the sport.
    """
    visited = _visit_in_app(walk, sport, timeout_ms)
    if visited is None:
        visited = _visit_page(context, CaptureTarget(sport, sport), url, timeout_ms)
    groups, links = visited
    return groups, _competition_routes(links, sport), _sport_routes(links)


def _visit_in_app(
    walk: AppWalk, sport: str, timeout_ms: int
) -> tuple[list[str], list[str]] | None:
    """
    Read one sport page inside the running application.

    Parameters
    ----------
    walk : AppWalk
        Running application the sport is opened in.
    sport : str
        Sport route slug to open.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    tuple[list[str], list[str]] or None
        Captured event row wrappers and the sportsbook routes the page links to,
        or None when the application did not show the sport.
    """
    try:
        page = walk.show(sport)
        if page is None:
            return None
        _select_prematch(page, timeout_ms)
        _restore_prematch_rows(page, timeout_ms)
        groups = _capture_rows(page, sport)
        routes = _unique(_read_page_routes(page) + _widen_competition_routes(page, timeout_ms))
        return groups, routes
    except PlaywrightError:
        walk.close()
        return None


def _queue_sports(pending: list[str], revealed: list[str]) -> None:
    """
    Add newly revealed sports to the walk queue, within the capture's bound.

    Parameters
    ----------
    pending : list[str]
        Sports still to walk, extended in place.
    revealed : list[str]
        Sport routes the last walked page advertised.
    """
    pending.extend(route for route in revealed if route not in pending)
    del pending[MAX_CAPTURED_SPORTS:]


def _capture_competitions(
    context: BrowserContext,
    competitions: list[str],
    url: str,
    timeout_ms: int,
) -> list[str]:
    """
    Walk every competition page the discovered routes name.

    Parameters
    ----------
    context : BrowserContext
        Browser context the pages are created in.
    competitions : list[str]
        Competition routes discovered from the hub and the sport pages.
    url : str
        Betsson hub URL used when a target is the hub itself.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    list[str]
        One marked wrapper per captured event row.

    Note
    ----
    A competition page is a strict pre-match listing, which is what makes the
    walk independent of the tab set a sport page happens to serve.
    """
    groups: list[str] = []
    walk = AppWalk(context, timeout_ms)
    try:
        for route in competitions[:MAX_CAPTURED_COMPETITIONS]:
            groups.extend(_capture_competition(walk, route, timeout_ms))
    finally:
        walk.close()
    return groups


def _capture_competition(walk: AppWalk, route: str, timeout_ms: int) -> list[str]:
    """
    Read one competition, inside the running application when it shows it.

    Parameters
    ----------
    walk : AppWalk
        Running application the competition is opened in.
    route : str
        Competition route to open.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    list[str]
        One marked wrapper per captured event row.
    """
    sport = _sport_of_route(route)
    try:
        page = walk.show(route, UPCOMING_VIEW_QUERY)
        if page is not None:
            _restore_prematch_rows(page, timeout_ms)
            return _capture_rows(page, sport)
    except PlaywrightError:
        walk.close()
    return _read_competition(walk.load(route), sport, timeout_ms)


class AppWalk:
    """
    Show one sportsbook page after another inside one running application.

    Parameters
    ----------
    context : BrowserContext
        Browser context the application page is created in.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Note
    ----
    Loading the application takes about ten seconds and showing another of its
    pages about one, so the walk changes the address the way the application's
    own links do instead of loading every page from the start.
    """

    def __init__(self, context: BrowserContext, timeout_ms: int) -> None:
        self._context = context
        self._timeout_ms = timeout_ms
        self._page: Page | None = None
        self._shown = 0

    def show(self, route: str, query: str = "") -> Page | None:
        """
        Show a page inside the running application.

        Parameters
        ----------
        route : str
            Sport or competition route to show.
        query : str
            Address query with its leading question mark, empty for none.

        Returns
        -------
        Page or None
            Page showing the route's own rows, or stated by the site to have no
            events; None when the page has to be loaded in full.
        """
        if self._page is None or self._shown >= PAGES_PER_APPLICATION:
            return None
        self._shown += 1
        answers: list[Response] = []
        listener = _table_listener(answers)
        self._page.on("response", listener)
        try:
            self._page.evaluate(OPEN_IN_APP_SCRIPT, f"{SPORTS_PATH}/{route}{query}")
            shown = _await_route_rows(self._page, route) or _states_no_events(answers)
        finally:
            self._page.remove_listener("response", listener)
        return self._page if shown else None

    def load(self, route: str) -> Page:
        """
        Load the application afresh on a competition page.

        Parameters
        ----------
        route : str
            Competition route to open.

        Returns
        -------
        Page
            New page that is loading the competition.
        """
        self.close()
        self._page = self._context.new_page()
        self._shown = 0
        _start_loading(self._page, route, self._timeout_ms)
        return self._page

    def start(self, url: str) -> None:
        """
        Load the application on the sports hub.

        Parameters
        ----------
        url : str
            Betsson hub URL to open.
        """
        self.close()
        page = self._context.new_page()
        page.set_default_timeout(self._timeout_ms)
        if not _goto(page, url, self._timeout_ms):
            page.close()
            return
        _await_rows(page, self._timeout_ms)
        self._page = page
        self._shown = 0

    def close(self) -> None:
        """
        Close the application page, if any.
        """
        if self._page is not None:
            self._page.close()
            self._page = None


def _table_listener(answers: list[Response]) -> Callable[[Response], None]:
    """
    Build a response listener that keeps the event-table answers.

    Parameters
    ----------
    answers : list[Response]
        List the listener adds the answers to.

    Returns
    -------
    Callable[[Response], None]
        Listener suitable for a Playwright response event.
    """

    def listener(response: Response) -> None:
        """
        Keep one response when it holds an event table.

        Parameters
        ----------
        response : Response
            Response the page received.
        """
        if EVENTS_TABLE_MARKER in response.url:
            answers.append(response)

    return listener


def _states_no_events(answers: list[Response]) -> bool:
    """
    Tell whether the site itself stated that a page has no events.

    Parameters
    ----------
    answers : list[Response]
        Event-table answers received for the page.

    Returns
    -------
    bool
        True when there is an answer and every answer counts zero events.
    """
    try:
        totals = [answer.json()["data"]["totalItemCount"] for answer in answers]
    except (PlaywrightError, ValueError, KeyError, TypeError):
        return False
    return bool(totals) and not any(totals)


def _await_route_rows(page: Page, route: str) -> bool:
    """
    Wait until a page shows a settled table holding only a route's own rows.

    Parameters
    ----------
    page : Page
        Browser page whose application was asked for the route.
    route : str
        Sport or competition route the rows must belong to.

    Returns
    -------
    bool
        True when the route's rows settled within the budget.
    """
    page.wait_for_timeout(IN_APP_PAUSE_MS)
    elapsed = IN_APP_PAUSE_MS
    previous = settled = 0
    while elapsed < IN_APP_TIMEOUT_MS:
        count = int(page.evaluate(COUNT_ROUTE_ROWS_SCRIPT, f"{SPORTS_PATH}/{route}/"))
        settled = settled + 1 if count > 0 and count == previous else 0
        if settled >= RENDER_SETTLED_POLLS:
            return True
        previous = count
        page.wait_for_timeout(RENDER_POLL_MS)
        elapsed += RENDER_POLL_MS
    return False


def _start_loading(page: Page, route: str, timeout_ms: int) -> None:
    """
    Start loading a competition page without waiting for it to render.

    Parameters
    ----------
    page : Page
        Browser page to navigate.
    route : str
        Competition route to open.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Note
    ----
    A page that does not answer stays blank, so it is read as having no rows
    instead of failing the capture.
    """
    page.set_default_timeout(timeout_ms)
    address = f"{BASE_URL}{SPORTS_PATH}/{route}{UPCOMING_VIEW_QUERY}"
    try:
        page.goto(address, wait_until="commit", timeout=timeout_ms)
    except PlaywrightError:
        return


def _read_competition(page: Page, sport: str, timeout_ms: int) -> list[str]:
    """
    Read the pre-match rows of a competition page that is loading.

    Parameters
    ----------
    page : Page
        Browser page already navigating to the competition.
    sport : str
        Provider sport slug the page belongs to.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    list[str]
        One marked wrapper per event row, empty when the page failed to load.
    """
    try:
        page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
        if page.url == BLANK_PAGE_URL:
            return []
        _await_rows(page, timeout_ms)
        _restore_prematch_rows(page, timeout_ms)
        return _capture_rows(page, sport)
    except PlaywrightError:
        return []


def _visit_page(
    context: BrowserContext,
    target: CaptureTarget,
    hub_url: str,
    timeout_ms: int,
) -> tuple[list[str], list[str]]:
    """
    Read one page's pre-match coupon and the public routes it links to.

    Parameters
    ----------
    context : BrowserContext
        Browser context the page is created in.
    target : CaptureTarget
        Route to open and the sport it belongs to; an empty route opens the hub.
    hub_url : str
        Betsson hub URL used when the target is the hub itself.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    tuple[list[str], list[str]]
        Captured event row wrappers and the sportsbook routes the page links to.

    Note
    ----
    Each target is read in a page of its own: reusing one page across the walk
    makes the coupon render unreliably, which silently loses whole routes. The
    rows are read before the all-leagues view is opened, because that view
    replaces the event table with a competition list.
    """
    navigation = hub_url if not target.route else f"{BASE_URL}{SPORTS_PATH}/{target.route}"
    page = context.new_page()
    page.set_default_timeout(timeout_ms)
    try:
        if not _goto(page, navigation, timeout_ms):
            return [], []
        _show_prematch_coupon(page, timeout_ms)
        groups = _capture_rows(page, target.sport)
        routes = _unique(_read_page_routes(page) + _widen_competition_routes(page, timeout_ms))
        return groups, routes
    finally:
        page.close()


def _show_prematch_coupon(page: Page, timeout_ms: int) -> None:
    """
    Wait for a page's coupon and ask it for its widest pre-match view.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Note
    ----
    Some sport sessions answer with an in-play-only table whatever the tab set,
    so the view is asked for again when it renders no pre-match row at all.
    """
    page.wait_for_timeout(NAVIGATION_PAUSE_MS)
    _await_rows(page, timeout_ms)
    _select_prematch(page, timeout_ms)
    _restore_prematch_rows(page, timeout_ms)


def _restore_prematch_rows(page: Page, timeout_ms: int) -> bool:
    """
    Ask a page again for its upcoming view when it renders no pre-match row.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.
    timeout_ms : int
        Maximum wait in milliseconds for the view to render.

    Returns
    -------
    bool
        True when the page ends up showing at least one pre-match row.

    Note
    ----
    A live-only table yields no quote, so re-requesting the view is what keeps a
    sport page that served only live rows from silently contributing nothing. A
    page that rendered no row at all is a route without a coupon rather than a
    live-only view, so it is left alone.
    """
    if _prematch_row_count(page) > 0:
        return True
    if _row_count(page) == 0:
        return False
    for selector in (UPCOMING_TAB_SELECTOR, PREMATCH_TAB_SELECTOR):
        if _request_prematch_view(page, selector, timeout_ms):
            return True
    return False


def _request_prematch_view(page: Page, selector: str, timeout_ms: int) -> bool:
    """
    Activate one view control and report whether pre-match rows appear.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.
    selector : str
        CSS selector of the view control to activate.
    timeout_ms : int
        Maximum wait in milliseconds for the view to render.

    Returns
    -------
    bool
        True when the control was activated and the coupon then showed at least
        one pre-match row.
    """
    if not _click_in_shadow(page, selector):
        return False
    page.wait_for_timeout(VIEW_SWITCH_PAUSE_MS)
    _await_rows(page, min(timeout_ms, VIEW_SETTLE_TIMEOUT_MS))
    return _prematch_row_count(page) > 0


def _prematch_row_count(page: Page) -> int:
    """
    Count the event rows of a page that are not in play.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.

    Returns
    -------
    int
        Number of rendered pre-match event rows, zero when the page shows only
        in-play rows or none at all.

    Note
    ----
    The coupon lives inside shadow roots, so the rows are counted by a script
    that walks them instead of by a light-DOM query that would find none.
    """
    return int(page.evaluate(COUNT_PREMATCH_ROWS_SCRIPT))


def _widen_competition_routes(page: Page, timeout_ms: int) -> list[str]:
    """
    Read the competition routes of a page's all-leagues view.

    Parameters
    ----------
    page : Page
        Browser page holding the rendered navigation.
    timeout_ms : int
        Maximum wait in milliseconds for the view to render.

    Returns
    -------
    list[str]
        Unique sportsbook routes that view links to, empty when the page offers
        no such view.

    Note
    ----
    A sport page only links to the competitions it highlights until this view is
    opened, so opening it is what makes the walk reach the whole sport instead
    of a sample of it.
    """
    if not _click_in_shadow(page, ALL_LEAGUES_TAB_SELECTOR):
        return []
    return _await_routes(page, timeout_ms)


def _await_routes(page: Page, timeout_ms: int) -> list[str]:
    """
    Wait until a page's sportsbook links stop arriving.

    Parameters
    ----------
    page : Page
        Browser page holding the rendered navigation.
    timeout_ms : int
        Maximum wait in milliseconds for the links to settle.

    Returns
    -------
    list[str]
        Unique routes read once the link list stopped growing.

    Note
    ----
    The all-leagues view appends its competitions in batches, so reading it once
    would capture only the first batch and silently lose the rest.
    """
    budget = min(timeout_ms, ROUTE_RENDER_TIMEOUT_MS)
    elapsed = 0
    previous: list[str] = []
    settled = 0
    while elapsed < budget:
        routes = _read_page_routes(page)
        settled = settled + 1 if routes and sorted(routes) == sorted(previous) else 0
        if settled >= RENDER_SETTLED_POLLS:
            return routes
        previous = routes
        page.wait_for_timeout(RENDER_POLL_MS)
        elapsed += RENDER_POLL_MS
    return previous


def _unique(values: list[str]) -> list[str]:
    """
    Keep the first occurrence of each value.

    Parameters
    ----------
    values : list[str]
        Values to filter.

    Returns
    -------
    list[str]
        Values without repeats, in their original order.
    """
    return list(dict.fromkeys(values))


def _read_page_routes(page: Page) -> list[str]:
    """
    Read the sportsbook routes below the sports hub that the page links to.

    Parameters
    ----------
    page : Page
        Browser page holding the rendered links.

    Returns
    -------
    list[str]
        Unique routes in link order, without the page's own path.
    """
    hub_path = SPORTS_PATH.strip("/")
    routes = (_sportsbook_route(link, hub_path) for link in page.evaluate(COLLECT_LINKS_SCRIPT))
    return [route for route in _unique(list(routes)) if route]


def _site_path(link: str) -> str:
    """
    Reduce a URL to its path below the site origin.

    Parameters
    ----------
    link : str
        Absolute or relative URL found in the rendered page.

    Returns
    -------
    str
        Path without query, fragment, or surrounding slashes.
    """
    path = link[len(BASE_URL) :] if link.startswith(BASE_URL) else link
    return path.split("?")[0].split("#")[0].strip("/")


def _sportsbook_route(link: str, hub_path: str) -> str:
    """
    Read the sportsbook route a link names.

    Parameters
    ----------
    link : str
        Absolute or relative URL found in the rendered page.
    hub_path : str
        Path of the hub page, which every sportsbook route sits under.

    Returns
    -------
    str
        Route below the hub path, or an empty string for a link outside it.

    Note
    ----
    The hub link itself and every section outside the sportsbook yield an empty
    route. A deeper path names a single event rather than the competition page
    the walk visits, so the extra segments are dropped.
    """
    path = _site_path(link)
    prefix = f"{hub_path.strip('/')}/" if hub_path else ""
    if not path.startswith(prefix):
        return ""
    segments = [segment for segment in path[len(prefix) :].split("/") if segment]
    return "/".join(segments[:COMPETITION_ROUTE_DEPTH])


def _sport_routes(routes: list[str]) -> list[str]:
    """
    Select the sport routes from a list of routes.

    Parameters
    ----------
    routes : list[str]
        Sports-prefix-relative routes discovered from a page.

    Returns
    -------
    list[str]
        Routes one segment deep that do not name a non-sport section.
    """
    return [
        route
        for route in routes
        if _depth(route) == SPORT_ROUTE_DEPTH and route not in NON_SPORT_SLUGS
    ]


def _competition_routes(routes: list[str], sport: str) -> list[str]:
    """
    Select the competition routes one sport advertises.

    Parameters
    ----------
    routes : list[str]
        Sports-prefix-relative routes discovered from a page.
    sport : str
        Provider sport slug whose competitions are selected.

    Returns
    -------
    list[str]
        Routes three segments deep that belong to the sport.
    """
    return [
        route
        for route in routes
        if _depth(route) == COMPETITION_ROUTE_DEPTH and route.startswith(f"{sport}/")
    ]


def _sport_of_route(route: str) -> str:
    """
    Read the sport slug a competition route belongs to.

    Parameters
    ----------
    route : str
        Sports-prefix-relative competition route.

    Returns
    -------
    str
        First route segment, which is the sport slug.
    """
    return route.split("/")[0]


def _depth(route: str) -> int:
    """
    Count the segments of a route.

    Parameters
    ----------
    route : str
        Sports-prefix-relative route.

    Returns
    -------
    int
        Number of path segments, zero for an empty route.
    """
    return len([segment for segment in route.split("/") if segment])


def _await_rows(page: Page, timeout_ms: int) -> int:
    """
    Wait until the coupon's event rows stop arriving.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.
    timeout_ms : int
        Navigation budget, used only when it is tighter than the render budget.

    Returns
    -------
    int
        Number of rows present once rendering settled, zero when the page has no
        coupon.

    Note
    ----
    The widget builds the table after the document loads and adds rows in
    batches, so a single fixed sleep either reads a half-built coupon or wastes
    time on a route with no events. A page that never renders a row is not an
    error, because the capture keeps the pages it did reach.
    """
    budget = min(timeout_ms, ROW_RENDER_TIMEOUT_MS)
    elapsed = 0
    previous = 0
    settled = 0
    while elapsed < budget:
        count = _row_count(page)
        settled = settled + 1 if count > 0 and count == previous else 0
        if settled >= RENDER_SETTLED_POLLS:
            return count
        previous = count
        page.wait_for_timeout(RENDER_POLL_MS)
        elapsed += RENDER_POLL_MS
    return previous


def _row_count(page: Page) -> int:
    """
    Count the event rows the page has rendered.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.

    Returns
    -------
    int
        Number of rendered event rows, including the ones still in play.

    Note
    ----
    The coupon lives inside shadow roots, so the rows are counted by a script
    that walks them instead of by a light-DOM query that would find none.
    """
    return int(page.evaluate(COUNT_ROWS_SCRIPT))


def _select_prematch(page: Page, timeout_ms: int) -> str:
    """
    Ask a page for the widest pre-match view it offers.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.
    timeout_ms : int
        Maximum wait in milliseconds for the view to render.

    Returns
    -------
    str
        Selector of the control that was activated, or an empty string when the
        page offered none.

    Note
    ----
    The site serves two tab sets. The dedicated pre-match control always wins,
    and the live-and-upcoming control is only activated when that one is absent;
    switching it re-ranks the table and restores the upcoming rows a live-only
    default view hides.
    """
    for selector in (PREMATCH_TAB_SELECTOR, UPCOMING_TAB_SELECTOR):
        if _click_in_shadow(page, selector):
            page.wait_for_timeout(VIEW_SWITCH_PAUSE_MS)
            _await_rows(page, min(timeout_ms, VIEW_SETTLE_TIMEOUT_MS))
            return selector
    return ""


def _click_in_shadow(page: Page, selector: str) -> bool:
    """
    Activate the first element matching a selector inside the shadow DOM.

    Parameters
    ----------
    page : Page
        Browser page holding the element.
    selector : str
        CSS selector to match.

    Returns
    -------
    bool
        True when a matching element was found and activated.

    Note
    ----
    The widget's controls live in shadow roots, where a Playwright locator only
    matches when every host is open, so the click is dispatched from a script
    that walks them.
    """
    try:
        return bool(page.evaluate(CLICK_SHADOW_SCRIPT, selector))
    except PlaywrightError:
        return False


def _capture_rows(page: Page, sport: str) -> list[str]:
    """
    Mark and read every rendered event row of the open page.

    Parameters
    ----------
    page : Page
        Browser page showing a rendered coupon.
    sport : str
        Sport route slug to fall back on when a row names no event link.

    Returns
    -------
    list[str]
        One wrapper per event row, carrying the capture metadata.
    """
    meta = {
        "group": GROUP_ATTRIBUTE,
        "sport": sport,
        "source": page.url,
        "sportAttribute": SPORT_ATTRIBUTE,
        "sourceAttribute": SOURCE_ATTRIBUTE,
        "rowSelector": EVENT_SELECTOR,
        "linkSelector": EVENT_LINK_SELECTOR,
        "sportsPrefix": SPORTS_PATH.strip("/"),
    }
    marked = page.evaluate(MARK_ROWS_SCRIPT, meta)
    return list(marked)


def _goto(page: Page, url: str, timeout_ms: int) -> bool:
    """
    Open a page, dismiss its notice, and report whether it loaded.

    Parameters
    ----------
    page : Page
        Browser page to navigate.
    url : str
        Absolute URL to open.
    timeout_ms : int
        Maximum wait in milliseconds for the navigation.

    Returns
    -------
    bool
        True when the document loaded and its notice was cleared.

    Note
    ----
    A failed navigation is reported instead of raised, because a capture keeps
    the pages it did reach. The navigation is attempted twice: the site's name
    service answers slowly at times, and trusting a single attempt loses whole
    routes to one transient resolution failure.
    """
    response = _load(page, url, timeout_ms)
    if response is None:
        response = _load(page, url, timeout_ms)
    if response is None or response.status >= 400:
        return False
    _accept_consent(page)
    return True


def _load(page: Page, url: str, timeout_ms: int) -> Response | None:
    """
    Open a URL once and report the response.

    Parameters
    ----------
    page : Page
        Browser page to navigate.
    url : str
        Absolute URL to open.
    timeout_ms : int
        Maximum wait in milliseconds for the navigation.

    Returns
    -------
    Response or None
        Navigation response, or None when the navigation did not complete.

    Note
    ----
    A network failure, such as a name that cannot be resolved, is reported as a
    missing response instead of being raised, so one unreachable route cannot
    end a whole walk.
    """
    try:
        return page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    except PlaywrightError:
        return None


def _accept_consent(page: Page) -> None:
    """
    Dismiss the cookie notice when it is covering the page.

    Parameters
    ----------
    page : Page
        Browser page to clear.
    """
    for label in CONSENT_BUTTON_LABELS:
        if _click_label(page, label):
            return


def _click_label(page: Page, label: str) -> bool:
    """
    Activate the first control carrying a label.

    Parameters
    ----------
    page : Page
        Browser page holding the control.
    label : str
        Accessible control name to match.

    Returns
    -------
    bool
        True when a matching control was found and activated.
    """
    control = page.get_by_role("button", name=label, exact=True)
    if not control.count():
        return False
    try:
        control.first.click(timeout=NOTICE_CLICK_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        return False
    return True


def _wrap_groups(parts: list[str]) -> str:
    """
    Combine marked event rows into one capture document.

    Parameters
    ----------
    parts : list[str]
        Marked event row wrappers.

    Returns
    -------
    str
        HTML document holding every captured group.
    """
    return (
        '<!doctype html><html lang="es"><head><meta charset="utf-8">'
        "<title>Betsson captured event rows</title></head><body>"
        + "\n".join(parts)
        + "</body></html>"
    )


# What: JavaScript function that returns the matching elements of one selector.
# Business rule: Betsson keeps the coupon inside shadow roots, so counting,
# clicking, and listing matches all need a walk that reaches them.
# Format: JavaScript arrow function taking a CSS selector and returning the
# matching elements as an array.
DEEP_QUERY_SCRIPT = """
(selector) => {
    const found = new Set();
    const walk = (node) => {
        if (!node || !node.querySelectorAll) return;
        for (const hit of node.querySelectorAll(selector)) found.add(hit);
        for (const el of node.querySelectorAll('*')) if (el.shadowRoot) walk(el.shadowRoot);
    };
    walk(document);
    return [...found];
}
"""

# What: JavaScript function that counts rendered event rows across shadow roots.
# Business rule: A page is only read once its coupon stopped growing, which
# means the count must see rows the light DOM does not hold.
# Format: JavaScript arrow function returning the number of event rows.
COUNT_ROWS_SCRIPT = f"""
() => ({DEEP_QUERY_SCRIPT.strip()})('{EVENT_SELECTOR}').length
"""

# What: JavaScript function that counts rendered pre-match event rows.
# Business rule: A page answering a pre-match request with in-play rows only
# cannot yield a quote, so the capture must be able to tell the two apart.
# Format: JavaScript arrow function returning the number of pre-match rows.
COUNT_PREMATCH_ROWS_SCRIPT = f"""
() => ({DEEP_QUERY_SCRIPT.strip()})('{EVENT_SELECTOR}:not(.{IN_PLAY_CLASS})').length
"""

# What: JavaScript function that counts event rows when all belong to one route.
# Business rule: Rows of the page being left must never be read as the rows of
# the page that was asked for, so a single foreign row makes the count zero.
# Format: JavaScript arrow function taking the route's path prefix and returning
# the number of event rows.
COUNT_ROUTE_ROWS_SCRIPT = f"""
(prefix) => {{
    const find = {DEEP_QUERY_SCRIPT.strip()};
    const links = find('{EVENT_LINK_SELECTOR}');
    const own = links.every(link => new URL(link.href, location.href).pathname.startsWith(prefix));
    return links.length && own ? find('{EVENT_SELECTOR}').length : 0;
}}
"""

# What: JavaScript function that opens an address inside the running application.
# Business rule: The application listens to address changes, exactly as it does
# for the browser's own back and forward buttons.
# Format: JavaScript arrow function taking a root-relative address.
OPEN_IN_APP_SCRIPT = """
(address) => {
    history.pushState({}, '', address);
    dispatchEvent(new PopStateEvent('popstate', { state: {} }));
}
"""

# What: JavaScript function that activates the first element matching a selector.
# Business rule: The pre-match control can live in a shadow root, so the click is
# dispatched from a walk instead of a locator.
# Format: JavaScript arrow function taking a CSS selector and returning whether
# an element was activated.
CLICK_SHADOW_SCRIPT = f"""
(selector) => {{
    const target = ({DEEP_QUERY_SCRIPT.strip()})(selector)[0];
    if (!target) return false;
    target.click();
    return true;
}}
"""

# What: JavaScript function that lists the targets the rendered page links to.
# Business rule: Public routes are discovered from the page itself instead of a
# hard-coded list that would drift as the site adds sports, and Betsson keeps
# those links inside shadow roots.
# Format: JavaScript arrow function returning absolute link targets.
COLLECT_LINKS_SCRIPT = f"""
() => [...new Set(({DEEP_QUERY_SCRIPT.strip()})('a[href]').map(link => link.href))]
"""

# What: JavaScript function that clones every rendered event row into a wrapper.
# Business rule: A captured row carries the sport and page it came from, with its
# shadow content inlined, so the parser never has to re-derive either and a plain
# HTML parse can read the odds.
# Format: JavaScript arrow function taking the capture metadata and returning one
# wrapper per event row.
MARK_ROWS_SCRIPT = """
(meta) => {
    const skip = new Set(['STYLE', 'SCRIPT', 'LINK']);
    const clone = (source) => {
        if (source.nodeType !== 1) return source.cloneNode(true);
        if (skip.has(source.tagName)) return null;
        const copy = source.cloneNode(false);
        for (const child of source.childNodes) {
            const built = clone(child);
            if (built) copy.appendChild(built);
        }
        if (source.shadowRoot) {
            const shadow = document.createElement('div');
            shadow.setAttribute('data-shadow', source.tagName.toLowerCase());
            for (const child of source.shadowRoot.childNodes) {
                const built = clone(child);
                if (built) shadow.appendChild(built);
            }
            copy.appendChild(shadow);
        }
        return copy;
    };
    const rows = (function collect(selector) {
        const found = new Set();
        const walk = (node) => {
            if (!node || !node.querySelectorAll) return;
            for (const hit of node.querySelectorAll(selector)) found.add(hit);
            for (const el of node.querySelectorAll('*')) if (el.shadowRoot) walk(el.shadowRoot);
        };
        walk(document);
        return [...found];
    })(meta.rowSelector);
    const sportOf = (row) => {
        const link = row.querySelector(meta.linkSelector);
        const path = link ? (link.getAttribute('href') || '') : '';
        const segments = path.split('?')[0].split('/').filter(Boolean);
        const index = segments.indexOf(meta.sportsPrefix);
        return segments[index + 1] || meta.sport;
    };
    return rows.map((row) => {
        const wrapper = document.createElement('div');
        wrapper.setAttribute(meta.group, '');
        wrapper.setAttribute(meta.sportAttribute, sportOf(row));
        wrapper.setAttribute(meta.sourceAttribute, meta.source);
        wrapper.appendChild(clone(row));
        return wrapper.outerHTML;
    });
}
"""

