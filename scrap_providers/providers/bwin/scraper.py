"""Read-only Playwright capture of Bwin's public sportsbook pages.

Bwin renders its coupon with an Angular grid that creates one competition group
after another while the coupon is scrolled, so this capture walks the coupon to
its end, reads the event rows each step renders, and stops at the raw HTML
checkpoint. Parsing and storage are a later step that reads the file this module
returns.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

from playwright.sync_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from ...common_functions.constants import DEFAULT_TIMEOUT_MS, USER_AGENT
from .errors import BwinError
from .parser import (
    COMPETITION_ATTRIBUTE,
    GROUP_ATTRIBUTE,
    MARKETS_ATTRIBUTE,
    MARKET_TITLE_SEPARATOR,
    SOURCE_ATTRIBUTE,
    SPORT_ATTRIBUTE,
)
from .storage import save_raw_html

# What: Bwin public site origin.
# Use case: Sport routes recorded by the capture are resolved against it.
# Format: Absolute HTTPS origin without a trailing slash.
BASE_URL = "https://www.bwin.es"

# What: Path segment that introduces the public sport routes of a Bwin URL.
# Use case: The sport a captured page shows is read from the segment after this
# one, so the recorded sport follows a route that redirected.
# Format: Single lowercase URL path segment.
SPORTS_PATH_MARKER = "sports"

# What: Path prefix of the public per-sport sportsbook routes.
# Use case: A sport route is turned into the page the capture walks.
# Format: Absolute path without a trailing slash.
SPORTS_PATH = f"/es/{SPORTS_PATH_MARKER}"

# What: Path template of a sport's public page.
# Use case: Builds the route the capture opens for each configured sport.
# Format: Format string taking the sport route segment.
SPORT_PATH_TEMPLATE = f"{SPORTS_PATH}/{{route}}"

# What: Sport routes captured in one run.
# Business rule: The football hub is the main pre-match coupon, and tennis and
# basketball are the two other public sports that price result markets without
# leaving the sport list. Bwin renumbers its routes, so a stale route that
# redirects is tolerated and a route that fails is skipped.
# Format: Ordered tuple of public sport route segments.
CAPTURE_ROUTES = ("fútbol-4", "tenis-5", "baloncesto-7")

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
# the grid create its remaining competition groups.
# Format: CSS class selector.
SCROLL_CONTAINER_SELECTOR = ".ng-scroll-viewport"

# What: CSS selector for the event link of a row.
# Use case: Two steps that render the same event are merged by this link, so an
# event the grid rebuilds is captured once.
# Format: CSS selector.
EVENT_LINK_SELECTOR = "a.grid-info-wrapper"

# What: Label the cookie notice's accept button carries.
# Business rule: The notice covers the coupon until its accept button is
# activated, so every captured page is cleared of it first. Bwin labels the
# button ``Aceptar`` followed by the scope it accepts, so the scope is matched
# as well rather than pinned to one variant.
# Format: Button label substring matched case-insensitively.
CONSENT_ACCEPT_LABEL = "Aceptar"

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

# What: Timeout for a sport page's coupon to finish rendering.
# Business rule: The grid needs several seconds before it creates its first
# group, so this bounds only the pages that genuinely render no coupon.
# Units: Milliseconds.
COUPON_RENDER_TIMEOUT_MS = 30_000

# What: Interval between checks that a sport page has finished rendering.
# Business rule: Groups and event rows arrive in batches, so the counts are
# polled until they stop growing rather than read once.
# Units: Milliseconds.
RENDER_POLL_MS = 1_000

# What: Number of settled polls that end the render wait.
# Business rule: Two unchanged polls in a row mean the grid stopped arriving,
# while a single quiet poll can be the gap between two batches.
# Units: Count of consecutive polls.
STABLE_POLLS = 2

# What: Distance scrolled towards the end of a coupon per step.
# Business rule: The grid creates a group only once scrolling reaches it, so the
# viewport is walked in viewport-sized steps until the position stops moving.
# Units: CSS pixels.
SCROLL_STEP_PX = 900

# What: Time one scroll step is given to settle.
# Business rule: A step must be long enough for the grid to create and price the
# groups it reveals.
# Units: Milliseconds.
SCROLL_SETTLE_MS = 1_500

# What: Greatest number of scroll steps used on one page.
# Business rule: A step can reveal further groups, and the bound keeps a page
# that keeps growing from looping without end.
# Units: Count of steps.
SCROLL_STEPS = 60

# What: Number of unchanged scroll steps that end the scroll walk.
# Business rule: A coupon has been read to its end once the scroll position and
# the captured row count both stop growing.
# Units: Count of consecutive steps.
SCROLL_SETTLED_STEPS = 2

# What: Page script that reads the coupon groups of one sport page.
# Business rule: The grid rebuilds rows as the coupon scrolls, so every step
# reports the rows it currently holds and the capture merges them by event link.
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
        return { key: link ? link.getAttribute('href') : '', html: node.outerHTML };
      }).filter(row => row.key && row.html),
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
    rows : dict[str, str]
        Outer HTML of the group's event rows, keyed by event link.

    Note
    ----
    Rows are keyed by link because the grid rebuilds them while the coupon
    scrolls, so the same event can be reported by several capture steps.
    """

    competition: str
    titles: tuple[str, ...]
    header: str
    rows: dict[str, str]


class BwinScrapeError(BwinError):
    """A live capture failed or returned no trustworthy HTML."""


def scrape_bwin(
    *,
    data_dir: Path,
    headless: bool = True,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str = "",
) -> tuple[Path, str]:
    """
    Capture public Bwin sport pages and save the raw HTML.

    Parameters
    ----------
    data_dir : Path
        Root directory for raw captures.
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        Bwin page URL to open, empty to capture every configured sport.

    Returns
    -------
    tuple[Path, str]
        Saved raw HTML path and the final URL reached after redirects.

    Raises
    ------
    BwinScrapeError
        If the live capture cannot produce trustworthy HTML.
    """
    captured_at = datetime.now(timezone.utc)
    targets = [url] if url else list(CAPTURE_ROUTES)
    html, final_url = _capture_pages(targets, headless=headless, timeout_ms=timeout_ms)
    return save_raw_html(data_dir, html, captured_at), final_url


def _capture_pages(
    targets: list[str], *, headless: bool, timeout_ms: int
) -> tuple[str, str]:
    """
    Render every requested page in one fresh browser.

    Parameters
    ----------
    targets : list[str]
        Pages to capture, as absolute URLs or sport route segments.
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
    One browser is reused for every page, because a fresh session per page is
    what makes Bwin serve an interstitials-only coupon.
    """
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless)
        try:
            context = browser.new_context(
                **CAPTURE_BROWSER_SETTINGS,
                user_agent=USER_AGENT,
                viewport=COUPON_VIEWPORT,
            )
            return _walk_sport_pages(context, targets, timeout_ms)
        finally:
            browser.close()


def _walk_sport_pages(
    context: BrowserContext, targets: list[str], timeout_ms: int
) -> tuple[str, str]:
    """
    Capture every requested page and combine the groups they rendered.

    Parameters
    ----------
    context : BrowserContext
        Browser context the capture pages are created in.
    targets : list[str]
        Pages to capture, as absolute URLs or sport route segments.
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
    """
    parts: list[str] = []
    first_url = ""
    for target in targets:
        captured = _capture_one_sport(context, target, timeout_ms)
        if captured is None:
            continue
        page_url, part = captured
        first_url = first_url or page_url
        parts.append(part)
    if not parts:
        raise BwinScrapeError("No event rows were rendered on any captured page")
    return _wrap_groups(parts), first_url


def _capture_one_sport(
    context: BrowserContext, target: str, timeout_ms: int
) -> tuple[str, str] | None:
    """
    Capture the coupon of one sport page.

    Parameters
    ----------
    context : BrowserContext
        Browser context the page is created in.
    target : str
        Absolute URL or sport route segment to open.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    tuple[str, str] or None
        Final URL and the page's marked groups, or None when the page renders no
        event row.

    Note
    ----
    A sport page that is unavailable or slow is skipped instead of failing the
    capture, so one bad route cannot discard the rest of the run.
    """
    page = context.new_page()
    page.set_default_timeout(timeout_ms)
    try:
        if not _open_sport_page(page, target, timeout_ms):
            return None
        return page.url, _capture_rows(page)
    finally:
        page.close()


def _open_sport_page(page: Page, target: str, timeout_ms: int) -> bool:
    """
    Open a sport page and clear its cookie notice.

    Parameters
    ----------
    page : Page
        Browser page to navigate.
    target : str
        Absolute URL or sport route segment to open.
    timeout_ms : int
        Maximum wait in milliseconds for the navigation.

    Returns
    -------
    bool
        True when the document loaded without a client or server error.

    Note
    ----
    A failed navigation is reported instead of raised, because a capture keeps
    the pages it did reach.
    """
    if not _goto(page, _absolute_url(target), timeout_ms):
        return False
    _accept_consent(page)
    return True


def _absolute_url(target: str) -> str:
    """
    Resolve a capture target into the page it names.

    Parameters
    ----------
    target : str
        Absolute URL, or a sport route segment.

    Returns
    -------
    str
        Absolute URL to open.
    """
    if target.startswith("http"):
        return target
    return f"{BASE_URL}{SPORT_PATH_TEMPLATE.format(route=target)}"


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
        True when the document loaded without a client or server error.

    Note
    ----
    A failed navigation is reported instead of raised, because a capture keeps
    the pages it did reach.
    """
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    except PlaywrightTimeoutError:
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
    A page without the notice is not an error, so the click is bounded and
    swallowed.
    """
    button = page.get_by_role("button", name=CONSENT_ACCEPT_LABEL, exact=False)
    if not button.count():
        return
    try:
        button.first.click(timeout=CONSENT_BUTTON_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        return
    page.wait_for_timeout(RENDER_POLL_MS)


def _capture_rows(page: Page) -> str:
    """
    Read the coupon of the page that is already open.

    Parameters
    ----------
    page : Page
        Browser page showing a rendered coupon.

    Returns
    -------
    str
        Marked group wrappers holding every event row that was rendered, empty
        when the page rendered none.
    """
    if not _await_coupon(page):
        return ""
    return _walk_coupon(page)


def _await_coupon(page: Page) -> bool:
    """
    Wait until the coupon's competition groups stop arriving.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.

    Returns
    -------
    bool
        True when at least one group rendered.

    Note
    ----
    The grid is built after the document loads and creates groups in batches, so
    a single fixed sleep either reads a half-built coupon or wastes time on a
    sport with no events. Polling until the counts stop growing adapts to both.
    """
    elapsed = 0
    stable = 0
    previous = (-1, -1)
    while elapsed < COUPON_RENDER_TIMEOUT_MS:
        counts = _coupon_counts(page)
        stable = stable + 1 if counts == previous else 0
        previous = counts
        if counts[0] and stable >= STABLE_POLLS:
            return True
        page.wait_for_timeout(RENDER_POLL_MS)
        elapsed += RENDER_POLL_MS
    return bool(previous[0])


def _coupon_counts(page: Page) -> tuple[int, int]:
    """
    Count the rendered groups and event rows of the open page.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.

    Returns
    -------
    tuple[int, int]
        Number of competition groups and number of event rows.
    """
    counted = page.evaluate(
        """(selectors) => [
            document.querySelectorAll(selectors.group).length,
            document.querySelectorAll(selectors.row).length,
        ]""",
        {"group": EVENT_GROUP_SELECTOR, "row": EVENT_ROW_SELECTOR},
    )
    return int(counted[0]), int(counted[1])


def _walk_coupon(page: Page) -> str:
    """
    Scroll the coupon to its end and read every group it rendered.

    Parameters
    ----------
    page : Page
        Browser page showing a rendered coupon.

    Returns
    -------
    str
        Marked group wrappers holding every event row that was rendered.
    """
    groups = _read_coupon(page)
    return _render_groups(groups, _route_of(page.url), page.url)


def _read_coupon(page: Page) -> dict[str, CapturedGroup]:
    """
    Read the coupon of one page, one scroll step at a time.

    Parameters
    ----------
    page : Page
        Browser page showing a rendered coupon.

    Returns
    -------
    dict[str, CapturedGroup]
        Captured groups in the order they were first seen.

    Note
    ----
    Each step reads the rows the grid currently holds, and rows an earlier step
    already reported are merged instead of read again.
    """
    groups: dict[str, CapturedGroup] = {}
    previous = None
    stable = 0
    for _ in range(SCROLL_STEPS):
        _merge_groups(groups, _read_groups(page))
        state = (_scroll_coupon(page), _total_rows(groups))
        stable = stable + 1 if state == previous else 0
        previous = state
        if stable >= SCROLL_SETTLED_STEPS:
            break
    return groups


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
        },
    )


def _merge_groups(groups: dict[str, CapturedGroup], records: list[dict]) -> None:
    """
    Add the event rows of one capture step to the groups already read.

    Parameters
    ----------
    groups : dict[str, CapturedGroup]
        Groups captured so far, keyed by competition and market titles.
    records : list[dict]
        Group records read from the page in one step.
    """
    for record in records:
        group = _group_for(groups, record)
        for row in record["rows"]:
            group.rows.setdefault(row["key"], row["html"])


def _group_for(groups: dict[str, CapturedGroup], record: dict) -> CapturedGroup:
    """
    Read, or start, the captured group one page record describes.

    Parameters
    ----------
    groups : dict[str, CapturedGroup]
        Groups captured so far, keyed by competition and market titles.
    record : dict
        Group record read from the page.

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


def _scroll_coupon(page: Page) -> int:
    """
    Scroll the coupon one step further towards its end.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.

    Returns
    -------
    int
        Scroll position reached after the step.
    """
    position = page.evaluate(
        SCROLL_COUPON_SCRIPT,
        {"container": SCROLL_CONTAINER_SELECTOR, "step": SCROLL_STEP_PX},
    )
    page.wait_for_timeout(SCROLL_SETTLE_MS)
    return int(position[1])


def _render_groups(groups: dict[str, CapturedGroup], sport: str, source_url: str) -> str:
    """
    Render every captured group as the wrapper the parser reads.

    Parameters
    ----------
    groups : dict[str, CapturedGroup]
        Captured groups in the order they were first seen.
    sport : str
        Sport route segment recorded with the groups, empty when the page named
        no sport.
    source_url : str
        Final URL of the page the groups were read from.

    Returns
    -------
    str
        One marked wrapper per captured group.
    """
    wrappers = [_group_wrapper(group, sport, source_url) for group in groups.values()]
    return "\n".join(wrapper for wrapper in wrappers if wrapper)


def _group_wrapper(group: CapturedGroup, sport: str, source_url: str) -> str:
    """
    Wrap one captured group into the markup the parser reads.

    Parameters
    ----------
    group : CapturedGroup
        Captured group to render.
    sport : str
        Sport route segment recorded with the group.
    source_url : str
        Final URL of the page the group was read from.

    Returns
    -------
    str
        Marked group wrapper holding its column headers and event rows.
    """
    if not group.rows:
        return ""
    attributes = {
        GROUP_ATTRIBUTE: "",
        SPORT_ATTRIBUTE: sport,
        SOURCE_ATTRIBUTE: source_url,
        COMPETITION_ATTRIBUTE: group.competition,
        MARKETS_ATTRIBUTE: MARKET_TITLE_SEPARATOR.join(group.titles),
    }
    rendered = " ".join(f'{name}="{value}"' for name, value in attributes.items())
    body = "\n".join([*group.headers, *group.rows.values()])
    return f"<div {rendered}>\n{body}\n</div>"


def _wrap_groups(parts: list[str]) -> str:
    """
    Combine captured groups into one rendered document.

    Parameters
    ----------
    parts : list[str]
        Marked group wrappers, one entry per captured page.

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


def _route_of(url: str) -> str:
    """
    Read the sport route segment of a page URL.

    Parameters
    ----------
    url : str
        Absolute page URL.

    Returns
    -------
    str
        Route segment that names the sport, or an empty string when the URL
        names none.

    Note
    ----
    The segment is read from the final URL, so a stale route that redirected is
    recorded as the sport the page actually showed.
    """
    parts = [part for part in urlsplit(url).path.split("/") if part]
    if SPORTS_PATH_MARKER not in parts:
        return ""
    index = parts.index(SPORTS_PATH_MARKER)
    return parts[index + 1] if len(parts) > index + 1 else ""
