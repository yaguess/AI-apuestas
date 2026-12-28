"""Read-only Playwright capture of Bwin's public sportsbook pages.

Bwin renders a coupon with an Angular grid and reuses the same page for every
listing of a sport: which events are shown is decided by the route that was
opened and by the widgets on it, not by a separate document per view.

============================  =============================================
Navigation                    What it selects
============================  =============================================
``/es/sports/todas``          Directory naming every public sport route
``/es/sports/<sport>``        A highlights page showing a few events only
``/es/sports/<sport>/apuestas``
                              The sport's whole coupon
calendar day tabs             One day of that coupon (Hoy, Manana, ...)
``/es/sports/<sport>/apuestas/competiciones``
                              Directory naming every entry of the sport
``/es/sports/<sport>/apuestas/<entry>``
                              A country or tournament coupon of that sport
============================  =============================================

Every sport route is discovered from the rendered page and its whole coupon is
walked. The country and tournament coupons are subsets of it, so they are only
walked on request.

A page is served pre-rendered and rebuilt once the application starts, which
blanks the coupon for several seconds, so a coupon is only read after the
application has requested its own fixtures. The coupon then grows by one batch
each time its end is reached. Rows are read one scroll step at a time and merged
by event link, because the grid rebuilds its rows while a coupon scrolls.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote, urlsplit

from playwright.sync_api import BrowserContext, Error as PlaywrightError, Page, Response
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from ...common_functions.browser import IMAGE_FREE_ARGUMENTS
from ...common_functions.constants import DEFAULT_TIMEOUT_MS, USER_AGENT
from .errors import BwinError
from .parser import (
    COMPETITION_ATTRIBUTE,
    GROUP_ATTRIBUTE,
    MARKETS_ATTRIBUTE,
    MARKET_TITLE_SEPARATOR,
    PARTICIPANT_SELECTOR,
    SOURCE_ATTRIBUTE,
    SPORT_ATTRIBUTE,
    sport_route_name,
)
from .storage import save_raw_html

# What: Bwin public site origin.
# Use case: Discovered routes are resolved against it.
# Format: Absolute HTTPS origin without a trailing slash.
BASE_URL = "https://www.bwin.es"

# What: Path segment that introduces the public sport routes of a Bwin URL.
# Use case: The sport of a captured page is read from the segment after it.
# Format: Single lowercase URL path segment.
SPORTS_PATH_MARKER = "sports"

# What: Path prefix of the public per-sport sportsbook routes.
# Use case: Discovered sport links are filtered and resolved with it.
# Format: Absolute path without a trailing slash.
SPORTS_PATH = f"/es/{SPORTS_PATH_MARKER}"

# What: Public route of the sport directory.
# Use case: Start of every wide capture, because it is the only page that names
# every sport the site offers.
# Format: Absolute path without a trailing slash.
SPORT_DIRECTORY_PATH = f"{SPORTS_PATH}/todas"

# What: Times the sport directory is opened before the capture fails.
# Business rule: Every sport is discovered there, so one interrupted load must
# not cost the whole provider.
# Units: Count of attempts.
DIRECTORY_ATTEMPTS = 3

# What: Path segment that introduces the competition routes of a sport.
# Use case: A country or tournament coupon hangs off the sport under it.
# Format: Single lowercase URL path segment.
APUESTAS_PATH_SEGMENT = "apuestas"

# What: Path segment of a sport's competition directory.
# Use case: Lists every country, tournament, and league coupon of the sport.
# Format: Single lowercase URL path segment.
COMPETITIONS_PATH_SEGMENT = "competiciones"

# What: Path template of a sport's competition directory.
# Use case: Builds the directory page of each discovered sport.
# Format: Format string taking the sport route segment.
COMPETITION_DIRECTORY_TEMPLATE = (
    f"{SPORTS_PATH}/{{route}}/{APUESTAS_PATH_SEGMENT}/{COMPETITIONS_PATH_SEGMENT}"
)

# What: Path template of a sport's whole coupon.
# Business rule: The sport's own page only shows a highlights widget, while this
# route lists every event the sport offers.
# Format: Format string taking the sport route segment.
SPORT_PATH_TEMPLATE = f"{SPORTS_PATH}/{{route}}/{APUESTAS_PATH_SEGMENT}"

# What: Directory entries that are views rather than sports.
# Business rule: The sport directory lists the live coupon, today's coupon, and
# navigation routes beside the sports, and only a route that names a sport owns a
# coupon worth capturing.
# Format: Tuple of lowercase route segments.
NON_SPORT_ROUTE_SEGMENTS = (
    "todas",
    "hoy",
    "directo",
    "news",
    "betbuilderplus",
    "apuestas",
)

# What: Sport names that never price a two-participant result.
# Business rule: Races and politics only sell outrights, so their coupons hold no
# quote and opening them would only lengthen the capture.
# Format: Tuple of lowercase accent-free route names without numeric suffix.
OUTRIGHT_SPORT_NAMES = (
    "biatlon",
    "ciclismo",
    "esqui-alpino",
    "esqui-de-fondo",
    "formula-1",
    "golf",
    "nascar",
    "politica",
    "salto-de-esqui",
)

# What: First-level directory segments that list entries instead of pricing them.
# Business rule: A sport's competition directory links itself, and a route that
# only lists other routes owns no coupon to capture.
# Format: Tuple of lowercase route segments.
DIRECTORY_ONLY_SEGMENTS = (COMPETITIONS_PATH_SEGMENT,)

# What: CSS selector for a rendered competition group.
# Use case: One group per competition is read together with its column headers.
# Format: CSS element selector.
EVENT_GROUP_SELECTOR = "ms-event-group"

# What: CSS selector for one rendered event row.
# Use case: Rows are the unit of the capture, because the grid rebuilds them.
# Format: CSS element selector list.
EVENT_ROW_SELECTOR = "ms-event, ms-six-pack-event"

# What: CSS selector for the header of a rendered competition group.
# Use case: Captured with the group, because it names the competition and holds
# the market column labels a row's prices belong to.
# Format: CSS class selector.
GROUP_HEADER_SELECTOR = ".eg-wrapper"

# What: CSS selector for the grid holding the coupon.
# Use case: The grid header names the market each column prices, which the
# parser needs to skip derived markets such as a set winner.
# Format: CSS element selector.
GRID_SELECTOR = "ms-grid"

# What: CSS selector for the market name of one grid column.
# Use case: Read in column order and recorded with the captured group.
# Format: CSS class selector.
GRID_TITLE_SELECTOR = ".group-title"

# What: CSS selector for the competition named by a group header.
# Use case: Recorded with the captured group as the competition of its events.
# Format: CSS class selector.
COMPETITION_SELECTOR = ".cgd-title"

# What: CSS selector for the element that scrolls a rendered coupon.
# Use case: The coupon lives in a widget viewport, and scrolling it is what makes
# the grid create its remaining competition groups. The side columns own such a
# viewport too, so only the one holding the main column is scrolled.
# Format: CSS selector.
SCROLL_CONTAINER_SELECTOR = ".ng-scroll-viewport:has(ms-main-column)"

# What: CSS selector for the marker shown while a coupon has further events.
# Business rule: The grid requests its next batch when this marker is reached, so
# a coupon still rendering it has not been read to its end.
# Format: CSS element selector.
SHOW_MORE_SELECTOR = "ms-grid-show-more"

# What: URL fragment of the request the application prices a coupon with.
# Business rule: The page is served pre-rendered and rebuilt when the application
# starts, so this request is what tells the live coupon from the snapshot.
# Format: Absolute path fragment.
FIXTURES_PATH_MARKER = "/bettingoffer/fixtures"

# What: Longest wait for the application to request a coupon's fixtures.
# Business rule: The application takes many seconds to start on a busy computer,
# and a coupon read earlier would be blanked while it is being read.
# Units: Milliseconds.
APPLICATION_START_TIMEOUT_MS = 45_000

# What: CSS selector for the event link of a row.
# Use case: Two steps that render the same event are merged by this link, so an
# event the grid rebuilds is captured once.
# Format: CSS selector.
EVENT_LINK_SELECTOR = "a.grid-info-wrapper"

# What: CSS selector for one day tab of a coupon calendar.
# Use case: Each tab holds one day of the coupon, and every tab is walked.
# Format: CSS element selector.
DAY_TAB_SELECTOR = 'ms-calendar-date-selector button[role="tab"]'

# What: CSS selector for one entry of a lazily rendered link list.
# Use case: The sport directory and the competition directories render their
# entries in batches, and this element is how many have arrived.
# Format: CSS selector.
LIST_ITEM_SELECTOR = "ms-list-item a[href]"

# What: Labels the cookie notice's accept button can carry.
# Business rule: The notice covers the coupon until its accept button is
# activated, and Bwin labels it ``Aceptar`` followed by the scope it accepts, so
# every variant is tried and the first that exists is activated.
# Format: Ordered tuple of button label substrings.
CONSENT_ACCEPT_LABELS = ("Aceptar todo", "Aceptar todas", "Aceptar")

# What: Locale and time zone asked of the captured browser.
# Business rule: Bwin labels its markets and kickoff times in Spanish civil time,
# so the capture must present the same locale and zone the quotes describe.
# Format: Dict of Playwright browser-context options.
CAPTURE_BROWSER_SETTINGS = {"locale": "es-ES", "timezone_id": "Europe/Madrid"}

# What: Window size asked of the captured coupon.
# Business rule: The coupon renders its market column headers and prices for a
# desktop layout, which is the layout the parser reads.
# Format: Dict of CSS pixel width and height.
COUPON_VIEWPORT = {"width": 1440, "height": 1400}

# What: Timeout for clicking a single cookie-consent button.
# Business rule: A notice variant that is absent or covered must not stall the
# whole capture.
# Units: Milliseconds.
CONSENT_BUTTON_TIMEOUT_MS = 5_000

# What: Timeout for one page's coupon to finish rendering.
# Business rule: The grid needs seconds after a navigation before it creates its
# first group, and a coupon is rebuilt in place when a day tab is activated, so
# this bounds the pages that render no coupon at all while staying short enough
# to walk the whole route tree.
# Units: Milliseconds.
COUPON_RENDER_TIMEOUT_MS = 30_000

# What: Timeout for one coupon to render on a per-competition route.
# Business rule: Several entries of a sport are directory pages rather than
# coupons, so their render wait is shorter than a sport coupon's to keep the walk
# over every entry affordable.
# Units: Milliseconds.
COUPON_ENTRY_TIMEOUT_MS = 10_000

# What: Interval between checks that a page has finished rendering.
# Business rule: Groups and event rows arrive in batches, so the coupon state is
# polled until it stops changing rather than read once.
# Units: Milliseconds.
RENDER_POLL_MS = 700

# What: Number of unchanged polls that end a render wait.
# Business rule: A day tab tears the coupon down and rebuilds it, so the first
# event link is part of the polled state and a few quiet polls are needed before
# the rebuild can be called finished.
# Units: Count of consecutive polls.
STABLE_POLLS = 3

# What: Greatest number of day tabs walked on one route.
# Business rule: The calendar widget lists the days it has, and the bound keeps a
# page that keeps adding tabs from looping without end.
# Units: Count of tabs.
DAY_TAB_LIMIT = 14

# What: Distance scrolled towards the end of a coupon per step.
# Business rule: The grid creates a group only once scrolling reaches it, so the
# coupon is walked in viewport-sized steps until it stops growing.
# Units: CSS pixels.
SCROLL_STEP_PX = 1_200

# What: Time one coupon scroll step is given to settle.
# Business rule: A step must be long enough for the grid to create and price the
# groups it reveals.
# Units: Milliseconds.
SCROLL_SETTLE_MS = 1_200

# What: Greatest number of scroll steps used on one coupon.
# Business rule: A step can reveal further groups, and the bound keeps a coupon
# that keeps growing from looping without end.
# Units: Count of steps.
SCROLL_STEPS = 120

# What: Number of unchanged scroll steps that end a walk with events pending.
# Business rule: The next batch takes seconds to arrive, so a coupon still
# announcing further events is given more steps before it is abandoned.
# Units: Count of consecutive steps.
PENDING_SETTLED_STEPS = 15

# What: Distance scrolled back before the end of a coupon is reached again.
# Business rule: The grid requests its next batch only when its marker comes into
# view, so a coupon already resting at its end would never request one.
# Units: CSS pixels.
SCROLL_BACK_PX = -1_500

# What: Number of unchanged scroll steps that end a scroll walk.
# Business rule: A coupon has been read to its end once the scroll position and
# the captured row count both stop growing.
# Units: Count of consecutive steps.
SCROLL_SETTLED_STEPS = 2

# What: Distance scrolled down a directory page per step.
# Business rule: A directory renders its entries only once scrolling reaches
# them, so the page is scrolled until the entry count stops growing.
# Units: CSS pixels.
LIST_SCROLL_PX = 1_500

# What: Time one directory scroll step is given to settle.
# Business rule: A step must be long enough for the next batch of entries.
# Units: Milliseconds.
LIST_SCROLL_SETTLE_MS = 1_500

# What: Greatest number of scroll steps used on one directory page.
# Units: Count of steps.
LIST_SCROLL_STEPS = 30

# What: Number of unchanged directory steps that end the directory walk.
# Units: Count of consecutive steps.
LIST_SETTLED_STEPS = 2

# What: Page script that reads the coupon state used to detect a settled page.
# Business rule: A day tab rebuilds the coupon, so the group count, the row
# count, and the first event link are read together and their stability is what
# tells the capture that the rebuild finished.
# Format: JavaScript arrow function taking the selectors to read.
COUPON_STATE_SCRIPT = """
(selectors) => {
  const groups = document.querySelectorAll(selectors.group);
  const first = groups.length ? groups[0].querySelector(selectors.link) : null;
  return [
    groups.length,
    document.querySelectorAll(selectors.row).length,
    first ? first.getAttribute('href') : '',
  ];
}
"""

# What: Page script that reads one coupon, one market grid at a time.
# Business rule: The grid rebuilds rows while a coupon scrolls, so each step
# reports the rows it holds together with the event link they are merged under.
# A row that names a tournament instead of participants prices a combination bet
# rather than a match result, so it is left out of the capture.
# Format: JavaScript arrow function taking the selectors to read.
CAPTURE_GROUPS_SCRIPT = """
(selectors) => {
  const record = (group) => {
    const grid = group.closest(selectors.grid);
    const title = group.querySelector(selectors.competition);
    const header = group.querySelector(selectors.header);
    return {
      competition: title ? title.textContent.trim() : '',
      titles: grid
        ? [...grid.querySelectorAll(selectors.title)].map(node => node.textContent.trim())
        : [],
      header: header ? header.outerHTML : '',
      rows: [...group.querySelectorAll(selectors.row)].map(node => {
        const link = node.querySelector(selectors.link);
        return {
          key: link ? link.getAttribute('href') : '',
          html: node.outerHTML,
          participants: node.querySelector(selectors.participant),
        };
      }).filter(row => row.key && row.html && row.participants)
        .map(row => ({ key: row.key, html: row.html })),
    };
  };
  return [...document.querySelectorAll(selectors.group)].map(record)
    .filter(group => group.rows.length);
}
"""

# What: Page script that scrolls the coupon viewport one step further.
# Business rule: The coupon scrolls in its own widget viewport rather than in the
# window, so the step is applied to that element and the window is used only when
# the viewport is absent.
# Format: JavaScript arrow function taking the container selector and step.
SCROLL_COUPON_SCRIPT = """
(meta) => {
  const node = document.querySelector(meta.container) || document.documentElement;
  const before = node.scrollTop;
  node.scrollTop = before + meta.step;
  return [before, node.scrollTop];
}
"""

# What: Page script that returns the coupon viewport to its top.
# Business rule: A day tab keeps the viewport where it was, so scrolling to the
# top before reading a tab keeps that day's first events from being skipped.
# Format: JavaScript arrow function taking the container selector.
RESET_COUPON_SCRIPT = """
(container) => {
  const node = document.querySelector(container) || document.documentElement;
  node.scrollTop = 0;
  return node.scrollTop;
}
"""

# What: Page script that reads the day tabs of a coupon calendar.
# Business rule: Which days a sport offers is rendered, not fixed, so the tabs
# are discovered per page instead of assumed.
# Format: JavaScript arrow function taking the tab selector.
DAY_TABS_SCRIPT = """
(selector) => [...document.querySelectorAll(selector)].map(node => ({
  id: node.id,
  selected: node.getAttribute('aria-selected') === 'true',
})).filter(tab => tab.id)
"""

# What: Page script that activates one day tab.
# Business rule: A day tab is a button that rebuilds the coupon in place, so it
# is activated by id instead of by navigating.
# Format: JavaScript arrow function taking the tab id.
SELECT_TAB_SCRIPT = """
(id) => {
  const node = document.getElementById(id);
  if (!node) return false;
  node.click();
  return true;
}
"""

# What: Page script that reads the links of a rendered directory page.
# Business rule: Routes are discovered from the page the site rendered, so a
# sport or competition Bwin adds or renumbers is picked up without a code change.
# Format: JavaScript arrow function taking the path fragment links must contain.
PAGE_LINKS_SCRIPT = """
(needle) => [...new Set([...document.querySelectorAll('a[href]')]
  .map(node => node.getAttribute('href'))
  .filter(href => href && href.includes(needle)))].slice(0, 400)
"""

# What: Page script that counts the entries rendered on a directory page.
# Business rule: Directory entries arrive in batches while the page scrolls, so
# this count is what the directory walk waits to settle.
# Format: JavaScript arrow function taking the entry selector.
LIST_COUNT_SCRIPT = """
(selector) => document.querySelectorAll(selector).length
"""


class CapturedGroup(NamedTuple):
    """
    One captured competition group and the markup read for it.

    Parameters
    ----------
    competition : str
        Competition name the group header rendered, empty when it named none.
    titles : tuple[str, ...]
        Market names the grid header gave the group's market columns.
    header : str
        Outer HTML of the group header, naming the competition and its columns.
    source : str
        URL of the page the group's rows were read from.
    rows : dict[str, str]
        Outer HTML of the group's event rows, keyed by event link.

    Note
    ----
    Rows are keyed by link because the grid rebuilds them while a coupon
    scrolls, so the same event can be reported by several capture steps.
    """

    competition: str
    titles: tuple[str, ...]
    header: str
    source: str
    rows: dict[str, str]


class BwinScrapeError(BwinError):
    """A live capture failed or returned no trustworthy HTML."""


def sport_routes_from(hrefs: list[str]) -> list[str]:
    """
    Read the sport routes a rendered directory page links to.

    Parameters
    ----------
    hrefs : list[str]
        Link targets the directory page rendered.

    Returns
    -------
    list[str]
        Unique sport route segments in directory order.

    Note
    ----
    Views the directory lists beside the sports, such as the live and today
    coupons, are dropped so only a route that names a sport is captured, and so
    are the sports that only sell outrights.
    """
    routes: list[str] = []
    for href in hrefs:
        segment = _sport_segment(href)
        if not segment or segment in NON_SPORT_ROUTE_SEGMENTS or segment in routes:
            continue
        if sport_route_name(segment) in OUTRIGHT_SPORT_NAMES:
            continue
        routes.append(segment)
    return routes


def competition_routes_from(hrefs: list[str], route: str) -> list[str]:
    """
    Read the competition routes a rendered directory page links to.

    Parameters
    ----------
    hrefs : list[str]
        Link targets the directory page rendered.
    route : str
        Sport route segment the entries must belong to.

    Returns
    -------
    list[str]
        Unique entries of the sport, in directory order.

    Note
    ----
    Only the first level of the directory is returned, because a country or
    tournament coupon aggregates the leagues it contains and the deeper routes it
    links to are its own subsets.
    """
    prefix = f"{SPORTS_PATH}/{route}/{APUESTAS_PATH_SEGMENT}/"
    routes: list[str] = []
    for href in hrefs:
        path = unquote(urlsplit(href).path)
        if not path.startswith(prefix):
            continue
        segment = path[len(prefix) :].strip("/")
        if not segment or "/" in segment or segment in DIRECTORY_ONLY_SEGMENTS:
            continue
        if segment not in routes:
            routes.append(segment)
    return routes


def scrape_bwin(
    *,
    data_dir: Path,
    headless: bool = True,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str = "",
    with_competitions: bool = False,
) -> tuple[Path, str]:
    """
    Capture Bwin's public pre-match coupon and save the raw HTML.

    Parameters
    ----------
    data_dir : Path
        Root directory for raw captures.
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        Single page to capture, empty to discover and walk every route.
    with_competitions : bool
        Whether each sport's country and tournament coupons are walked too.

    Returns
    -------
    tuple[Path, str]
        Saved raw HTML path and the final URL of the first captured page.

    Raises
    ------
    BwinScrapeError
        If the live capture cannot produce trustworthy HTML.
    """
    captured_at = datetime.now(timezone.utc)
    html, final_url = _capture_pages(
        url, with_competitions, headless=headless, timeout_ms=timeout_ms
    )
    return save_raw_html(data_dir, html, captured_at), final_url


def _capture_pages(
    url: str, with_competitions: bool, *, headless: bool, timeout_ms: int
) -> tuple[str, str]:
    """
    Render every requested route in one fresh browser.

    Parameters
    ----------
    url : str
        Single page to capture, empty to discover and walk every route.
    with_competitions : bool
        Whether each sport's country and tournament coupons are walked too.
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    tuple[str, str]
        Combined rendered HTML and the final URL of the first captured page.

    Raises
    ------
    BwinScrapeError
        If no page renders a single event row.

    Note
    ----
    One browser is reused for every route, because a fresh session per route is
    what makes Bwin serve an interstitials-only coupon.
    """
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless, args=IMAGE_FREE_ARGUMENTS)
        try:
            context = browser.new_context(
                **CAPTURE_BROWSER_SETTINGS,
                user_agent=USER_AGENT,
                viewport=COUPON_VIEWPORT,
            )
            return _walk_pages(context, url, with_competitions, timeout_ms)
        finally:
            browser.close()


def _walk_pages(
    context: BrowserContext, url: str, with_competitions: bool, timeout_ms: int
) -> tuple[str, str]:
    """
    Capture every route the capture covers and combine the groups they rendered.

    Parameters
    ----------
    context : BrowserContext
        Browser context the capture pages are created in.
    url : str
        Single page to capture, empty to discover and walk every route.
    with_competitions : bool
        Whether each sport's country and tournament coupons are walked too.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    tuple[str, str]
        Combined rendered HTML and the final URL of the first captured page.

    Raises
    ------
    BwinScrapeError
        If no page renders a single event row.

    Note
    ----
    A single page URL captures that page only, while discovery captures every
    sport coupon and, when requested, the country and tournament coupons of
    every sport.
    """
    targets = [url] if url else _discover_routes(context, timeout_ms)
    walk_entries = with_competitions and not url
    parts, first_url = _capture_all(context, targets, walk_entries, timeout_ms)
    if not parts:
        raise BwinScrapeError("No event rows were rendered on any captured page")
    return _wrap_groups(parts), first_url


def _capture_all(
    context: BrowserContext, targets: list[str], with_competitions: bool, timeout_ms: int
) -> tuple[list[str], str]:
    """
    Capture the coupon of every target route.

    Parameters
    ----------
    context : BrowserContext
        Browser context the capture pages are created in.
    targets : list[str]
        Routes or absolute URLs to capture.
    with_competitions : bool
        Whether each sport's country and tournament coupons are walked too.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    tuple[list[str], str]
        Marked group wrappers and the final URL of the first captured route.

    Note
    ----
    A route that renders no coupon is skipped instead of failing the capture, so
    one unavailable sport cannot discard the rest of the run.
    """
    parts: list[str] = []
    first_url = ""
    for target in targets:
        captured = _capture_sport(context, target, with_competitions, timeout_ms)
        if captured is None:
            continue
        page_url, part = captured
        first_url = first_url or page_url
        parts.append(part)
    return parts, first_url


def _discover_routes(context: BrowserContext, timeout_ms: int) -> list[str]:
    """
    Read every sport route the site's directory links to.

    Parameters
    ----------
    context : BrowserContext
        Browser context the directory page is created in.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    list[str]
        Sport route segments in directory order.

    Raises
    ------
    BwinScrapeError
        If the directory does not load or names no sport.
    """
    page = context.new_page()
    page.set_default_timeout(timeout_ms)
    try:
        url = f"{BASE_URL}{SPORT_DIRECTORY_PATH}"
        if not any(_open_page(page, url, timeout_ms) for _ in range(DIRECTORY_ATTEMPTS)):
            raise BwinScrapeError(f"Bwin sport directory did not load: {url}")
        _reveal_lists(page)
        routes = sport_routes_from(_page_links(page, SPORTS_PATH))
    finally:
        page.close()
    if not routes:
        raise BwinScrapeError("No sport routes were rendered on the Bwin directory")
    return routes


def _capture_sport(
    context: BrowserContext, target: str, with_competitions: bool, timeout_ms: int
) -> tuple[str, str] | None:
    """
    Capture the coupon of one route in a page of its own.

    Parameters
    ----------
    context : BrowserContext
        Browser context the page is created in.
    target : str
        Sport route segment or absolute URL to open.
    with_competitions : bool
        Whether the sport's country and tournament coupons are walked too.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    tuple[str, str] or None
        Final URL and the route's marked groups, or None when it renders no
        coupon.
    """
    page = context.new_page()
    page.set_default_timeout(timeout_ms)
    try:
        return _read_route(page, target, with_competitions, timeout_ms)
    except PlaywrightError:
        return None
    finally:
        page.close()


def _read_route(
    page: Page, target: str, with_competitions: bool, timeout_ms: int
) -> tuple[str, str] | None:
    """
    Read the coupon of one route, and of the entries that route lists.

    Parameters
    ----------
    page : Page
        Browser page to navigate and read.
    target : str
        Sport route segment, absolute path, or absolute URL to open.
    with_competitions : bool
        Whether the sport's country and tournament coupons are walked too.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    tuple[str, str] or None
        Final URL and the route's marked groups, or None when it renders no
        coupon.
    """
    if not _open_coupon(page, _absolute_url(target), timeout_ms):
        return None
    sport = _sport_segment(page.url)
    groups: dict[str, CapturedGroup] = {}
    _read_sport_coupon(page, groups, timeout_ms)
    if with_competitions:
        _read_competitions(page, sport, groups, timeout_ms)
    if not groups:
        return None
    return page.url, _render_groups(groups, sport)


def _read_sport_coupon(
    page: Page, groups: dict[str, CapturedGroup], timeout_ms: int
) -> None:
    """
    Capture a sport's coupon, loading it once more when it stays incomplete.

    Parameters
    ----------
    page : Page
        Browser page showing the sport's coupon.
    groups : dict[str, CapturedGroup]
        Groups captured so far, extended with the coupon's groups.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Note
    ----
    The application sometimes fails to start or to deliver a batch, and one bad
    load must not cost a sport its events.
    """
    _read_coupon(page, groups, COUPON_RENDER_TIMEOUT_MS)
    if _is_incomplete(page, groups) and _open_coupon(page, page.url, timeout_ms):
        _read_coupon(page, groups, COUPON_RENDER_TIMEOUT_MS)


def _is_incomplete(page: Page, groups: dict[str, CapturedGroup]) -> bool:
    """
    Report whether a sport's coupon was not read to its end.

    Parameters
    ----------
    page : Page
        Browser page the coupon was read in.
    groups : dict[str, CapturedGroup]
        Groups captured from the coupon.

    Returns
    -------
    bool
        True when nothing was read or the coupon still announces events.
    """
    return not groups or _has_more_events(page)


def _read_competitions(
    page: Page, sport: str, groups: dict[str, CapturedGroup], timeout_ms: int
) -> None:
    """
    Capture the country and tournament coupons a sport's directory lists.

    Parameters
    ----------
    page : Page
        Browser page the competition coupons are read in.
    sport : str
        Sport route segment whose entries are walked.
    groups : dict[str, CapturedGroup]
        Groups captured so far, extended with the entries' groups.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Note
    ----
    The directory renders its entries in batches, so it is scrolled until the
    entry count settles before the entries are read.
    """
    if not _open_page(page, _absolute_url(_competition_directory(sport)), timeout_ms):
        return
    prefix = f"{SPORTS_PATH}/{sport}/{APUESTAS_PATH_SEGMENT}/"
    _reveal_lists(page)
    for entry in competition_routes_from(_page_links(page, prefix), sport):
        _capture_entry(page, f"{prefix}{entry}", groups, timeout_ms)


def _capture_entry(
    page: Page, route: str, groups: dict[str, CapturedGroup], timeout_ms: int
) -> None:
    """
    Capture the coupon of one country or tournament route.

    Parameters
    ----------
    page : Page
        Browser page the entry is read in.
    route : str
        Absolute path of the entry to open.
    groups : dict[str, CapturedGroup]
        Groups captured so far, extended with the entry's groups.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Note
    ----
    An entry whose page renders no coupon is skipped, because several entries of
    a sport are directory pages rather than coupons, and an entry the browser
    refuses or aborts is skipped as well, so one unavailable route cannot discard
    the sport's other coupons.
    """
    try:
        if not _open_coupon(page, _absolute_url(route), timeout_ms):
            return
        _read_coupon(page, groups, COUPON_ENTRY_TIMEOUT_MS)
    except PlaywrightError:
        return


def _read_coupon(page: Page, groups: dict[str, CapturedGroup], timeout_ms: int) -> None:
    """
    Capture one route's coupon, one calendar day at a time.

    Parameters
    ----------
    page : Page
        Browser page showing the route's coupon.
    groups : dict[str, CapturedGroup]
        Groups captured so far, extended with this route's groups.
    timeout_ms : int
        Maximum wait in milliseconds for the coupon to render.

    Note
    ----
    A route without a coupon contributes nothing, and a route whose calendar
    lists several days contributes every day of it.
    """
    if not _await_coupon(page, timeout_ms):
        return
    _walk_coupon(page, groups)
    for tab in _day_tabs(page)[:DAY_TAB_LIMIT]:
        _open_day_tab(page, tab, timeout_ms)
        _walk_coupon(page, groups)


def _open_day_tab(page: Page, tab: dict, timeout_ms: int) -> None:
    """
    Activate one day tab of the coupon calendar.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.
    tab : dict
        Day tab record read from the calendar.
    timeout_ms : int
        Maximum wait in milliseconds for the rebuilt coupon to render.

    Note
    ----
    The tab that is already active needs no activation, and a tab that rebuilds
    the coupon is waited for before the coupon is read again.
    """
    if tab["selected"]:
        return
    page.evaluate(SELECT_TAB_SCRIPT, tab["id"])
    page.evaluate(RESET_COUPON_SCRIPT, SCROLL_CONTAINER_SELECTOR)
    _await_coupon(page, timeout_ms)


def _day_tabs(page: Page) -> list[dict]:
    """
    Read the day tabs the coupon calendar renders.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.

    Returns
    -------
    list[dict]
        One record per day tab in calendar order, empty when the route renders
        no calendar.
    """
    return page.evaluate(DAY_TABS_SCRIPT, DAY_TAB_SELECTOR)


def _open_coupon(page: Page, url: str, timeout_ms: int) -> bool:
    """
    Open a coupon and wait until the application has taken it over.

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
        True when the document loaded without a client or server error.

    Note
    ----
    A page whose application never requests fixtures is still reported as open,
    because its pre-rendered coupon can be read.
    """
    started: list[str] = []

    def listener(response: Response) -> None:
        """
        Note a fixtures response of the application.

        Parameters
        ----------
        response : Response
            Response the page received.
        """
        if FIXTURES_PATH_MARKER in response.url:
            started.append(response.url)

    page.on("response", listener)
    try:
        if not _open_page(page, url, timeout_ms):
            return False
        waited = 0
        while not started and waited < APPLICATION_START_TIMEOUT_MS:
            page.wait_for_timeout(RENDER_POLL_MS)
            waited += RENDER_POLL_MS
    finally:
        page.remove_listener("response", listener)
    return True


def _open_page(page: Page, url: str, timeout_ms: int) -> bool:
    """
    Open a page and clear its cookie notice.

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
        True when the document loaded without a client or server error.

    Note
    ----
    A failed navigation is reported instead of raised, because a capture keeps
    the routes it did reach.
    """
    if not _goto(page, url, timeout_ms):
        return False
    _accept_consent(page)
    return True


def _goto(page: Page, url: str, timeout_ms: int) -> bool:
    """
    Open a page and report whether it loaded.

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
        True when the site answered without a client or server error.

    Note
    ----
    A failed navigation is reported instead of raised, because a capture keeps
    the routes it did reach. Bwin's client rewrites its own route while a page
    loads, which aborts the navigation the browser started, so an aborted
    navigation is one of the outcomes a route can have. On a busy computer the
    page's scripts can outlast the time limit although its pre-rendered content
    has arrived, so a document that is still loading counts as open.
    """
    try:
        response = page.goto(url, wait_until="commit", timeout=timeout_ms)
        page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    except PlaywrightTimeoutError:
        return page.url == url
    except PlaywrightError:
        return False
    return response is None or response.status < 400


def _accept_consent(page: Page) -> None:
    """
    Dismiss the cookie notice covering the coupon.

    Parameters
    ----------
    page : Page
        Browser page showing the notice.

    Note
    ----
    A page without the notice is not an error, so every click is bounded and
    swallowed.
    """
    for label in CONSENT_ACCEPT_LABELS:
        button = page.get_by_role("button", name=label, exact=False)
        if not button.count():
            continue
        try:
            button.first.click(timeout=CONSENT_BUTTON_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            continue
        page.wait_for_timeout(RENDER_POLL_MS)
        return


def _await_coupon(page: Page, timeout_ms: int) -> bool:
    """
    Wait until the coupon of the open page stops being rebuilt.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.
    timeout_ms : int
        Maximum wait in milliseconds for the coupon to settle.

    Returns
    -------
    bool
        True when the page settled with at least one competition group.

    Note
    ----
    The grid is built after the document loads and is rebuilt in place when a
    day tab is activated, so the group count, the row count, and the first event
    link are polled together until they stop changing. A page that never renders
    a group is reported instead of waited for.
    """
    elapsed = 0
    stable = 0
    previous = None
    while elapsed < timeout_ms:
        state = _coupon_state(page)
        stable = stable + 1 if state == previous else 0
        previous = state
        if state[0] and stable >= STABLE_POLLS:
            return True
        page.wait_for_timeout(RENDER_POLL_MS)
        elapsed += RENDER_POLL_MS
    return False


def _coupon_state(page: Page) -> tuple:
    """
    Read the state that tells whether a coupon is still being rebuilt.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.

    Returns
    -------
    tuple
        Group count, row count, and first event link of the rendered coupon.
    """
    return tuple(
        page.evaluate(
            COUPON_STATE_SCRIPT,
            {
                "group": EVENT_GROUP_SELECTOR,
                "row": EVENT_ROW_SELECTOR,
                "link": EVENT_LINK_SELECTOR,
            },
        )
    )


def _walk_coupon(page: Page, groups: dict[str, CapturedGroup]) -> None:
    """
    Scroll the coupon to its end and merge every group it rendered.

    Parameters
    ----------
    page : Page
        Browser page showing a rendered coupon.
    groups : dict[str, CapturedGroup]
        Groups captured so far, extended with the coupon's groups.

    Note
    ----
    Each step reads the rows the grid currently holds, and rows an earlier step
    already reported are merged instead of read again. A coupon that announces
    further events is given longer to deliver them.
    """
    previous = None
    stable = 0
    for _ in range(SCROLL_STEPS):
        _merge_groups(groups, _read_groups(page), page.url)
        state = (_advance_coupon(page, stalled=stable > 0), _total_rows(groups))
        stable = stable + 1 if state == previous else 0
        previous = state
        if stable >= PENDING_SETTLED_STEPS:
            break
        if stable >= SCROLL_SETTLED_STEPS and not _has_more_events(page):
            break


def _has_more_events(page: Page) -> bool:
    """
    Report whether the coupon still announces further events.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.

    Returns
    -------
    bool
        True when the grid renders its marker for a pending batch.
    """
    return page.locator(SHOW_MORE_SELECTOR).count() > 0


def _advance_coupon(page: Page, *, stalled: bool) -> int:
    """
    Move the coupon one step further towards its end.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.
    stalled : bool
        Whether the previous step changed nothing, so the end of the coupon has
        to be reached again to be noticed.

    Returns
    -------
    int
        Scroll position reached after the step.

    Note
    ----
    The way back down covers the distance scrolled up as well, because a coupon
    that stops short of its end looks as if it were still moving.
    """
    if not stalled:
        return _scroll_coupon(page, SCROLL_STEP_PX)
    _scroll_coupon(page, SCROLL_BACK_PX)
    return _scroll_coupon(page, SCROLL_STEP_PX - SCROLL_BACK_PX)


def _scroll_coupon(page: Page, step_px: int) -> int:
    """
    Scroll the coupon by one step.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.
    step_px : int
        Distance to scroll in CSS pixels, negative to scroll back.

    Returns
    -------
    int
        Scroll position reached after the step.
    """
    position = page.evaluate(
        SCROLL_COUPON_SCRIPT,
        {"container": SCROLL_CONTAINER_SELECTOR, "step": step_px},
    )
    page.wait_for_timeout(SCROLL_SETTLE_MS)
    return int(position[1])


def _reveal_lists(page: Page) -> None:
    """
    Scroll a directory page until its entry list stops arriving.

    Parameters
    ----------
    page : Page
        Browser page showing a directory.

    Note
    ----
    A directory renders its entries in batches as the page scrolls, so a single
    read would see only the first batch.
    """
    previous = -1
    stable = 0
    for _ in range(LIST_SCROLL_STEPS):
        page.mouse.wheel(0, LIST_SCROLL_PX)
        page.wait_for_timeout(LIST_SCROLL_SETTLE_MS)
        count = _list_count(page)
        stable = stable + 1 if count == previous else 0
        previous = count
        if count and stable >= LIST_SETTLED_STEPS:
            return


def _list_count(page: Page) -> int:
    """
    Count the entry links a directory page has rendered.

    Parameters
    ----------
    page : Page
        Browser page showing a directory.

    Returns
    -------
    int
        Number of rendered entry links.
    """
    return int(page.evaluate(LIST_COUNT_SCRIPT, LIST_ITEM_SELECTOR))


def _page_links(page: Page, needle: str) -> list[str]:
    """
    Read the rendered links of a page that contain a path fragment.

    Parameters
    ----------
    page : Page
        Browser page holding the links.
    needle : str
        Path fragment a link must contain to be returned.

    Returns
    -------
    list[str]
        Link targets in render order.
    """
    return list(page.evaluate(PAGE_LINKS_SCRIPT, needle))


def _read_groups(page: Page) -> list[dict]:
    """
    Read the groups the grid currently renders.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.

    Returns
    -------
    list[dict]
        One record per rendered group, holding its columns and event rows.
    """
    return page.evaluate(
        CAPTURE_GROUPS_SCRIPT,
        {
            "group": EVENT_GROUP_SELECTOR,
            "row": EVENT_ROW_SELECTOR,
            "header": GROUP_HEADER_SELECTOR,
            "grid": GRID_SELECTOR,
            "title": GRID_TITLE_SELECTOR,
            "competition": COMPETITION_SELECTOR,
            "link": EVENT_LINK_SELECTOR,
            "participant": PARTICIPANT_SELECTOR,
        },
    )


def _merge_groups(
    groups: dict[str, CapturedGroup], records: list[dict], source: str
) -> None:
    """
    Add the event rows of one capture step to the groups already read.

    Parameters
    ----------
    groups : dict[str, CapturedGroup]
        Groups captured so far, keyed by competition and market titles.
    records : list[dict]
        Group records read from the page in one step.
    source : str
        URL of the page the records were read from.
    """
    for record in records:
        group = _group_for(groups, record, source)
        for row in record["rows"]:
            group.rows.setdefault(row["key"], row["html"])


def _group_for(
    groups: dict[str, CapturedGroup], record: dict, source: str
) -> CapturedGroup:
    """
    Read, or start, the captured group one page record describes.

    Parameters
    ----------
    groups : dict[str, CapturedGroup]
        Groups captured so far, keyed by competition and market titles.
    record : dict
        Group record read from the page.
    source : str
        URL of the page the record was read from.

    Returns
    -------
    CapturedGroup
        Captured group the record's rows belong to.

    Note
    ----
    A widget grid renders no competition name, so two widget groups that price
    different markets stay apart by their titles.
    """
    key = _group_key(record)
    group = groups.get(key)
    if group is not None:
        return group
    group = CapturedGroup(
        competition=record["competition"],
        titles=tuple(record["titles"]),
        header=record["header"],
        source=source,
        rows={},
    )
    groups[key] = group
    return group


def _group_key(record: dict) -> str:
    """
    Build the identity one captured group is merged under.

    Parameters
    ----------
    record : dict
        Group record read from the page.

    Returns
    -------
    str
        Competition name and market titles that describe the group.
    """
    titles = ",".join(record["titles"])
    return f"{record['competition']}|{titles}"


def _total_rows(groups: dict[str, CapturedGroup]) -> int:
    """
    Count the event rows captured so far.

    Parameters
    ----------
    groups : dict[str, CapturedGroup]
        Groups captured so far.

    Returns
    -------
    int
        Number of event rows captured across every group.
    """
    return sum(len(group.rows) for group in groups.values())


def _render_groups(groups: dict[str, CapturedGroup], sport: str) -> str:
    """
    Render every captured group as the wrapper the parser reads.

    Parameters
    ----------
    groups : dict[str, CapturedGroup]
        Captured groups in the order they were first seen.
    sport : str
        Sport route segment recorded with the groups.

    Returns
    -------
    str
        One marked wrapper per captured group.
    """
    wrappers = [_group_wrapper(group, sport) for group in groups.values()]
    return "\n".join(wrapper for wrapper in wrappers if wrapper)


def _group_wrapper(group: CapturedGroup, sport: str) -> str:
    """
    Wrap one captured group into the markup the parser reads.

    Parameters
    ----------
    group : CapturedGroup
        Captured group to render.
    sport : str
        Sport route segment recorded with the group.

    Returns
    -------
    str
        Marked group wrapper holding its header and event rows.
    """
    if not group.rows:
        return ""
    attributes = {
        GROUP_ATTRIBUTE: "",
        SPORT_ATTRIBUTE: sport,
        SOURCE_ATTRIBUTE: group.source,
        COMPETITION_ATTRIBUTE: group.competition,
        MARKETS_ATTRIBUTE: MARKET_TITLE_SEPARATOR.join(group.titles),
    }
    rendered = " ".join(f'{name}="{value}"' for name, value in attributes.items())
    body = "\n".join([group.header, *group.rows.values()])
    return f"<div {rendered}>\n{body}\n</div>"


def _wrap_groups(parts: list[str]) -> str:
    """
    Combine captured groups into one rendered document.

    Parameters
    ----------
    parts : list[str]
        Marked group wrappers, one entry per captured route.

    Returns
    -------
    str
        Combined HTML document holding every captured group.
    """
    return (
        '<!doctype html><html lang="es"><head><meta charset="utf-8">'
        "<title>Bwin public sportsbook capture</title></head><body>"
        + "\n".join(parts)
        + "</body></html>"
    )


def _sport_segment(url: str) -> str:
    """
    Read the sport route segment of a URL.

    Parameters
    ----------
    url : str
        Absolute or relative URL.

    Returns
    -------
    str
        Route segment that names the sport, or an empty string when the URL
        names none.

    Note
    ----
    The segment is decoded, because a rendered link and the URL a browser
    reaches carry the same route with different escaping.
    """
    parts = [part for part in urlsplit(url).path.split("/") if part]
    if SPORTS_PATH_MARKER not in parts:
        return ""
    index = parts.index(SPORTS_PATH_MARKER)
    return unquote(parts[index + 1]) if len(parts) > index + 1 else ""


def _competition_directory(route: str) -> str:
    """
    Build the path of a sport's competition directory.

    Parameters
    ----------
    route : str
        Sport route segment.

    Returns
    -------
    str
        Absolute path of the directory.
    """
    return COMPETITION_DIRECTORY_TEMPLATE.format(route=route)


def _absolute_url(target: str) -> str:
    """
    Resolve a capture target into the page it names.

    Parameters
    ----------
    target : str
        Absolute URL, absolute path, or sport route segment.

    Returns
    -------
    str
        Absolute URL to open.
    """
    if target.startswith("http"):
        return target
    if target.startswith("/"):
        return f"{BASE_URL}{target}"
    return f"{BASE_URL}{SPORT_PATH_TEMPLATE.format(route=target)}"

