"""Read-only Playwright capture of Betsson's public sportsbook pages.

Betsson renders its coupon with an Angular micro front end that keeps the event
table inside shadow roots, so a plain page dump holds none of the odds. This
capture walks the public sports hub, every sport route the navigation advertises,
and every competition route those pages link to, asks each page for its
pre-match view, and serializes every rendered event row with its shadow content
inlined, which is the only way the coupon reaches the raw HTML checkpoint.
Parsing and storage are a later step that reads the file this module returns.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from playwright.sync_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from ...common_functions.constants import DEFAULT_TIMEOUT_MS, USER_AGENT
from .errors import BetssonError
from .parser import (
    EVENT_SELECTOR,
    GROUP_ATTRIBUTE,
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
# Business rule: The site serves two tab sets, and this one is the wide view that
# lists upcoming events when a dedicated pre-match control is absent.
# Format: CSS attribute selector.
UPCOMING_TAB_SELECTOR = '[test-id="tab.liveAndUpcoming"]'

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
RENDER_POLL_MS = 2_000

# What: Pause after activating a page's pre-match or league view.
# Business rule: Each activation re-renders the whole event table, so the next
# read needs a moment before it can see the second render.
# Units: Milliseconds.
VIEW_SWITCH_PAUSE_MS = 3_000

# What: Timeout for a re-rendered event table to settle.
# Business rule: A view switch is expected to finish quickly; a longer wait
# would only repeat the budget of the initial render.
# Units: Milliseconds.
VIEW_SETTLE_TIMEOUT_MS = 15_000

# What: Pause after each sequential navigation.
# Business rule: Keeps the walk polite towards the public site, which serves
# every page from the same origin without a rate limit.
# Units: Milliseconds.
NAVIGATION_PAUSE_MS = 1_000

# What: Pause after expanding a page's league list.
# Business rule: The list renders its competitions after activation, so the
# links are only readable once it has settled.
# Units: Milliseconds.
LEAGUE_PAUSE_MS = 4_000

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

# What: Sport whose competitions are offered as event groups on the hub.
# Business rule: The hub renders football's competitions as a list of leagues,
# so that one sport is expanded before its competition routes are read.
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
        ``baloncesto/nba/nba``.
    sport : str
        Provider sport slug the page belongs to, used as the sport fallback for
        a row that names no event link.

    Note
    ----
    Keeping the pair together lets one page walker serve both the sport and the
    competition stage without re-deriving the slug from the route.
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
        browser = playwright.chromium.launch(headless=headless)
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
    Walk the hub and, when asked, every sport and competition the hub exposes.

    Parameters
    ----------
    context : BrowserContext
        Browser context the pages are created in.
    url : str
        Betsson hub URL whose rendered links name the public routes.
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
    The hub is always read, because it is the one page that renders the popular
    pre-match events of every sport, including the ones whose own page serves a
    live-only table in a given session.
    """
    groups = _capture_target(context, CaptureTarget("", ""), url, timeout_ms)
    if not all_pages:
        return groups
    targets = _discover_targets(context, url, timeout_ms)
    for target in targets:
        groups.extend(_capture_target(context, target, url, timeout_ms))
    return groups


def _capture_target(
    context: BrowserContext,
    target: CaptureTarget,
    hub_url: str,
    timeout_ms: int,
) -> list[str]:
    """
    Capture the pre-match coupon of one target on a page of its own.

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
    list[str]
        One marked wrapper per rendered event row, empty when none rendered.

    Note
    ----
    Every target is read in a fresh page: reusing one page across the walk makes
    the coupon render unreliably, which silently loses whole routes. A route
    that is unavailable or slow is skipped instead of failing the capture.
    """
    navigation = hub_url if not target.route else f"{BASE_URL}{SPORTS_PATH}/{target.route}"
    page = context.new_page()
    page.set_default_timeout(timeout_ms)
    try:
        if not _goto(page, navigation, timeout_ms):
            return []
        page.wait_for_timeout(NAVIGATION_PAUSE_MS)
        _await_rows(page, timeout_ms)
        _select_prematch(page, timeout_ms)
        return _capture_rows(page, target.sport)
    finally:
        page.close()


def _discover_targets(context: BrowserContext, url: str, timeout_ms: int) -> list[CaptureTarget]:
    """
    Enumerate the sport and competition routes the site navigation exposes.

    Parameters
    ----------
    context : BrowserContext
        Browser context the discovery pages are created in.
    url : str
        Betsson hub URL to read.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    list[CaptureTarget]
        Every sport route first, then every competition route, without repeats.

    Note
    ----
    The walk visits each sport page and reads its links, because neither the hub
    nor a single page lists all of a sport's competitions. A route that never
    loads contributes only itself to the enumeration and is dropped early.
    """
    routes = _read_routes(context, url, timeout_ms)
    sports = _sport_routes(routes)[:MAX_CAPTURED_SPORTS]
    competition_routes: list[str] = list(_competition_routes(routes))
    for sport in sports:
        routes_on_page = _read_route_page(context, sport, timeout_ms)
        competition_routes.extend(_competition_routes(routes_on_page, sport))
    targets = [CaptureTarget(sport, sport) for sport in sports]
    targets.extend(
        CaptureTarget(route, _sport_of_route(route)) for route in _unique(competition_routes)
    )
    return targets[: MAX_CAPTURED_SPORTS + MAX_CAPTURED_COMPETITIONS]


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


def _read_routes(context: BrowserContext, url: str, timeout_ms: int) -> list[str]:
    """
    Read the sportsbook routes the hub page links to.

    Parameters
    ----------
    context : BrowserContext
        Browser context the hub page is created in.
    url : str
        Betsson hub URL to read.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    list[str]
        Unique sports-prefix-relative routes in link order, empty when the hub
        did not load.

    Note
    ----
    The hub offers its popular football competitions in a league list that only
    renders its links once the list is activated, so that one page is expanded
    before its routes are read.
    """
    page = context.new_page()
    page.set_default_timeout(timeout_ms)
    try:
        if not _goto(page, url, timeout_ms):
            return []
        page.wait_for_timeout(NAVIGATION_PAUSE_MS)
        _await_rows(page, timeout_ms)
        _select_prematch(page, timeout_ms)
        _expand_league_groups(page, PRIMARY_SPORT_SLUG)
        return _read_page_routes(page, url)
    finally:
        page.close()


def _read_route_page(context: BrowserContext, route: str, timeout_ms: int) -> list[str]:
    """
    Read the route links one page of the walk exposes.

    Parameters
    ----------
    context : BrowserContext
        Browser context the page is created in.
    route : str
        Sports-prefix-relative route to read.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    list[str]
        Unique routes the page links to, empty when the page did not load.

    Note
    ----
    A sport page renders its competitions as event groups, so the groups are
    activated before the links are read. A route that never loads is reported as
    empty, which keeps its own page out of the walk.
    """
    page = context.new_page()
    page.set_default_timeout(timeout_ms)
    try:
        if not _goto(page, f"{BASE_URL}{SPORTS_PATH}/{route}", timeout_ms):
            return []
        page.wait_for_timeout(NAVIGATION_PAUSE_MS)
        _await_rows(page, timeout_ms)
        _select_prematch(page, timeout_ms)
        _expand_league_groups(page, route.split("/")[0])
        return _read_page_routes(page, f"{BASE_URL}{SPORTS_PATH}/{route}")
    finally:
        page.close()


def _read_page_routes(page: Page, url: str) -> list[str]:
    """
    Read the sportsbook routes below the hub path that the page links to.

    Parameters
    ----------
    page : Page
        Browser page holding the rendered links.
    url : str
        Betsson URL that defines the path a sportsbook route sits under.

    Returns
    -------
    list[str]
        Unique routes in link order, without the page's own path.
    """
    hub_path = _site_path(url)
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

    Note
    ----
    Only the first three segments are kept, because a deeper path names an event
    rather than the competition page the capture walks.
    """
    path = link[len(BASE_URL) :] if link.startswith(BASE_URL) else link
    segments = path.split("?")[0].split("#")[0].strip("/").split("/")
    return "/".join(segments[:COMPETITION_ROUTE_DEPTH])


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
    route, which the caller drops.
    """
    path = _site_path(link)
    prefix = f"{hub_path.strip('/')}/" if hub_path else ""
    if not path.startswith(prefix):
        return ""
    return path[len(prefix) :].rstrip("/")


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
    while elapsed < budget:
        count = _row_count(page)
        if count > 0 and count == previous:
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
    and the live-and-upcoming control is only activated to re-rank its table
    when the other set is missing; switching it restores the upcoming rows that
    a live-only default view hides.
    """
    for selector in (PREMATCH_TAB_SELECTOR, UPCOMING_TAB_SELECTOR):
        if _click_in_shadow(page, selector):
            page.wait_for_timeout(VIEW_SWITCH_PAUSE_MS)
            _await_rows(page, min(timeout_ms, VIEW_SETTLE_TIMEOUT_MS))
            return selector
    return ""


def _expand_league_groups(page: Page, sport: str) -> int:
    """
    Activate the league groups a page lists for one sport.

    Parameters
    ----------
    page : Page
        Browser page holding the league list.
    sport : str
        Provider sport slug whose groups are activated.

    Returns
    -------
    int
        Number of league groups that were activated.

    Note
    ----
    Betsson renders a sport's competitions as event groups whose event rows are
    only created once the group is activated, and only the primary sport's
    leagues carry links that make them worth a page of their own. Groups are
    reported as activated once, so repeating the call cannot loop forever.
    """
    if sport != PRIMARY_SPORT_SLUG:
        return 0
    activated = 0
    for group in _deep_elements(page, EXPANDABLE_GROUP_SELECTOR):
        if group in _EXPANDED_GROUPS:
            continue
        _EXPANDED_GROUPS.add(group)
        if _click_in_shadow(page, EXPANDABLE_GROUP_SELECTOR):
            activated += 1
    if activated:
        page.wait_for_timeout(LEAGUE_PAUSE_MS)
    return activated


def _deep_elements(page: Page, selector: str) -> list:
    """
    List the elements one selector matches across a page's shadow roots.

    Parameters
    ----------
    page : Page
        Browser page to read.
    selector : str
        CSS selector to match.

    Returns
    -------
    list
        Matching element handles, empty when nothing matches.
    """
    return page.evaluate(DEEP_QUERY_SCRIPT, selector)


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
    except PlaywrightTimeoutError:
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
    the pages it did reach.
    """
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    except PlaywrightTimeoutError:
        return False
    if response is not None and response.status >= 400:
        return False
    _accept_consent(page)
    return True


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


# What: League groups a page has already had activated during one capture.
# Business rule: A group is activated once per capture, which stops a repeated
# expansion pass from clicking the same header forever.
# Format: Set of element handles held for the lifetime of the capture process.
_EXPANDED_GROUPS: set = set()

# What: CSS selector for one league group a page can render.
# Business rule: Betsson renders a sport's competitions as expandable groups,
# and a collapsed group holds no event rows.
# Format: CSS type-attribute selector.
EXPANDABLE_GROUP_SELECTOR = 'obg-uiuplift-accordion-item[test-id="group"][collapsed]'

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
