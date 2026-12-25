"""Read-only Playwright capture of Sportium's public sportsbook pages.

Sportium renders its coupon with a client-side widget that receives prices over
a socket held by a service worker, so the DOM is the only dependable source and
this capture stops at the raw HTML checkpoint. Parsing and storage are a later
step that reads the file this module returns.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from ...common_functions.constants import DEFAULT_TIMEOUT_MS, USER_AGENT
from .errors import SportiumError
from .parser import (
    COMPETITION_ATTRIBUTE,
    COMPETITION_SELECTOR,
    GROUP_ATTRIBUTE,
    SOURCE_ATTRIBUTE,
    SPORT_ATTRIBUTE,
)
from .storage import save_raw_html

# What: Sportium public site root.
# Use case: Relative routes discovered in the page are resolved against it.
# Format: Absolute HTTPS origin without a trailing slash.
BASE_URL = "https://www.sportium.es"

# What: Sportium public sports hub page.
# Use case: Default navigation target for live captures; it renders the full
# sport navigation and the highlighted event groups, which the plain landing
# page does not.
# Format: Absolute HTTPS URL.
DEFAULT_URL = f"{BASE_URL}/apuestas/deporte"

# What: Path prefix of the public per-sport routes.
# Use case: A discovered sport slug is turned into its own listing page.
# Format: Absolute path without a trailing slash.
SPORTS_PATH = "/apuestas/sports"

# What: Path suffix of a sport's same-day listing page.
# Use case: Today's listing renders every competition and match of one sport.
# Format: Absolute path suffix without a leading slash.
TODAY_PATH_SUFFIX = "/matches/today"

# What: Path segment that marks a competition route.
# Use case: Competition links are discovered by this segment and visited
# individually so a deep capture reaches more than the sport highlights.
# Format: Absolute path segment with surrounding slashes.
COMPETITION_PATH_SEGMENT = "/competitions/"

# What: Path segment that marks a per-sport route.
# Use case: The sport slug is read from a competition link so each captured
# group is attributed the right sport.
# Format: Absolute path segment with surrounding slashes.
SPORT_PATH_SEGMENT = "/sports/"

# What: CSS selector for a rendered event group.
# Use case: One group per competition is captured together with its header.
# Format: CSS attribute selector.
EVENT_GROUP_SELECTOR = '[data-testid="ta-EventListGroup"]'

# What: CSS selector for the sport entries of the site navigation.
# Use case: Sport slugs are discovered from the rendered page instead of a
# hard-coded list that would drift.
# Format: CSS attribute-prefix selector.
SPORT_ITEM_SELECTOR = '[data-testid^="ta-SportItem-"]'

# What: CSS selector for the competition named by a page subtitle.
# Use case: A competition route renders a header that lists market columns
# instead of a name, and this subtitle is where the name actually is.
# Format: CSS attribute selector.
PAGE_SUBTITLE_SELECTOR = '[data-testid="ta-subTitleText"]'

# What: CSS selector for links to individual competitions.
# Use case: Deep captures follow these links to list every match of a
# competition rather than only the highlighted ones.
# Format: CSS attribute selector.
COMPETITION_LINK_SELECTOR = 'a[href*="/competitions/"]'

# What: Sport test-id prefix stripped to read a sport slug.
# Use case: Turns the navigation entry's test id into the route slug.
# Format: Lowercase attribute-value prefix.
SPORT_ITEM_PREFIX = "ta-SportItem-"

# What: Button labels that dismiss the cookie notice.
# Business rule: The notice covers the coupon until it is accepted, so every
# captured page is cleared of it first.
# Format: Ordered tuple of exact Spanish button labels.
CONSENT_BUTTON_LABELS = ("Aceptar", "Aceptar todo", "Aceptar todas")

# What: Locale asked of the captured browser.
# Business rule: Market names and page labels must match the Spanish market the
# quotes describe.
# Format: BCP 47 language tag.
BROWSER_LOCALE = "es-ES"

# What: Timezone asked of the captured browser.
# Business rule: Kickoff labels are read from the page, so the browser must use
# the same civil time the provider displays.
# Format: IANA time zone identifier.
BROWSER_TIMEZONE = "Europe/Madrid"

# What: Timeout for clicking a single consent button.
# Business rule: An absent or covered button must not stall the whole capture.
# Units: Milliseconds.
CONSENT_CLICK_TIMEOUT_MS = 3_000

# What: Default number of competitions captured per sport.
# Business rule: A bound keeps one capture from spending an unbounded amount of
# time on a sport with hundreds of competitions, while still reaching far more
# matches than the sport highlights.
# Units: Count of competitions.
DEFAULT_MAX_COMPETITIONS_PER_SPORT = 4

# What: Pause after a page renders before its groups are read.
# Business rule: The widget fills the coupon after load, so an immediate read
# would capture an empty list.
# Units: Milliseconds.
RENDER_PAUSE_MS = 2_500

# What: Pause after expanding one round of collapsed competition groups.
# Business rule: A group's events are only created once its header is activated,
# so each expansion round needs a moment before the next one is measured.
# Units: Milliseconds.
EXPAND_PAUSE_MS = 2_500

# What: Greatest number of expansion rounds used on one page.
# Business rule: A round can reveal further collapsed groups, and the bound keeps
# a pathological page from looping without end.
# Units: Count of rounds.
EXPAND_ROUNDS = 12


class SportiumScrapeError(SportiumError):
    """A live capture failed or returned no trustworthy HTML."""


def scrape_sportium(
    *,
    data_dir: Path,
    headless: bool = True,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str = DEFAULT_URL,
    max_competitions_per_sport: int = DEFAULT_MAX_COMPETITIONS_PER_SPORT,
) -> tuple[Path, str]:
    """
    Capture public Sportium sport pages and save the raw HTML.

    Parameters
    ----------
    data_dir : Path
        Root directory for raw captures.
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        Sportium page URL to open.
    max_competitions_per_sport : int
        Greatest number of competitions to capture for one sport.

    Returns
    -------
    tuple[Path, str]
        Saved raw HTML path and the final URL reached after redirects.

    Raises
    ------
    SportiumScrapeError
        If the live capture cannot produce trustworthy HTML.
    """
    captured_at = datetime.now(timezone.utc)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless)
        try:
            context = browser.new_context(
                locale=BROWSER_LOCALE,
                timezone_id=BROWSER_TIMEZONE,
                user_agent=USER_AGENT,
                viewport={"width": 1440, "height": 1400},
            )
            page = context.new_page()
            page.set_default_timeout(timeout_ms)
            html = _capture_pages(page, url, timeout_ms, max_competitions_per_sport)
            final_url = page.url
        finally:
            browser.close()

    raw_path = save_raw_html(data_dir, html, captured_at)
    return raw_path, final_url


def _capture_pages(page: Page, url: str, timeout_ms: int, max_per_sport: int) -> str:
    """
    Capture the sport hub plus every reachable competition of each sport.

    Parameters
    ----------
    page : Page
        Browser page used for the capture.
    url : str
        Sportium page URL to open first.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    max_per_sport : int
        Greatest number of competitions to capture for one sport.

    Returns
    -------
    str
        Combined rendered HTML marking every captured event group.

    Raises
    ------
    SportiumScrapeError
        If the sports hub cannot be opened at all.
    """
    if not _goto(page, url, timeout_ms):
        raise SportiumScrapeError(f"Sportium sports hub page did not load: {url}")
    _accept_consent(page)
    _await_sport_navigation(page, timeout_ms)
    parts = _capture_sport_pages(page, timeout_ms)
    parts.extend(_capture_competition_pages(page, timeout_ms, max_per_sport))
    if not parts:
        raise SportiumScrapeError("No event groups were rendered on any captured page")
    return _wrap_groups(parts)


def _await_sport_navigation(page: Page, timeout_ms: int) -> None:
    """
    Wait for the sport navigation to render on the open page.

    Parameters
    ----------
    page : Page
        Browser page holding the navigation.
    timeout_ms : int
        Maximum wait in milliseconds for the navigation to appear.

    Note
    ----
    The hub is a client-side widget, so the navigation does not exist in the
    first document and reading it immediately discovers no sport at all. A page
    without a sport navigation is not an error, so the wait is bounded and
    swallowed.
    """
    try:
        page.locator(SPORT_ITEM_SELECTOR).first.wait_for(
            state="attached", timeout=timeout_ms
        )
    except PlaywrightTimeoutError:
        return


def _capture_sport_pages(page: Page, timeout_ms: int) -> list[str]:
    """
    Capture today's listing of every sport the page advertises.

    Parameters
    ----------
    page : Page
        Browser page used for the capture.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    list[str]
        One marked wrapper per rendered event group.
    """
    parts: list[str] = []
    for slug in _discover_sport_slugs(page):
        parts.extend(_capture_one_sport(page, slug, timeout_ms))
    return parts


def _capture_competition_pages(
    page: Page, timeout_ms: int, max_per_sport: int
) -> list[str]:
    """
    Capture the competitions linked from the sport listings.

    Parameters
    ----------
    page : Page
        Browser page used for the capture.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    max_per_sport : int
        Greatest number of competitions to capture for one sport.

    Returns
    -------
    list[str]
        One marked wrapper per rendered event group.
    """
    parts: list[str] = []
    captured: dict[str, int] = {}
    for sport, href in _discover_competition_routes(page):
        if captured.get(sport, 0) >= max_per_sport:
            continue
        captured[sport] = captured.get(sport, 0) + 1
        parts.extend(_capture_one_competition(page, sport, href, timeout_ms))
    return parts


def _capture_one_sport(page: Page, slug: str, timeout_ms: int) -> list[str]:
    """
    Capture one sport's same-day listing.

    Parameters
    ----------
    page : Page
        Browser page used for the capture.
    slug : str
        Sport route slug discovered from the page.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    list[str]
        One marked wrapper per rendered event group.

    Note
    ----
    A sport that is unavailable or slow is skipped instead of failing the
    capture, so one bad route cannot discard the rest of the run.
    """
    if not _goto(page, f"{BASE_URL}{SPORTS_PATH}/{slug}{TODAY_PATH_SUFFIX}", timeout_ms):
        return []
    return _capture_rendered_groups(page, slug, timeout_ms)


def _capture_one_competition(
    page: Page, sport: str, href: str, timeout_ms: int
) -> list[str]:
    """
    Capture one competition's full match list.

    Parameters
    ----------
    page : Page
        Browser page used for the capture.
    sport : str
        Sport route slug the competition belongs to.
    href : str
        Root-relative competition route discovered from the page.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    list[str]
        One marked wrapper per rendered event group.

    Note
    ----
    A competition that is unavailable or slow is skipped instead of failing the
    capture, so one bad route cannot discard the rest of the run.
    """
    if not _goto(page, f"{BASE_URL}{href}", timeout_ms):
        return []
    return _capture_rendered_groups(page, sport, timeout_ms)


def _capture_rendered_groups(page: Page, sport: str, timeout_ms: int) -> list[str]:
    """
    Read the event groups of the page that is already open.

    Parameters
    ----------
    page : Page
        Browser page showing a rendered coupon.
    sport : str
        Sport route slug the groups belong to.
    timeout_ms : int
        Maximum wait in milliseconds for the coupon to render.

    Returns
    -------
    list[str]
        One marked wrapper per rendered event group, empty when none rendered.
    """
    _accept_consent(page)
    _await_groups(page, timeout_ms)
    _expand_groups(page)
    if not page.locator(EVENT_GROUP_SELECTOR).count():
        return []
    return _capture_groups(
        page,
        sport=sport,
        source_url=page.url,
        competition=_competition_name(page),
    )


def _await_groups(page: Page, timeout_ms: int) -> None:
    """
    Wait for the coupon to render its first competition group.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.
    timeout_ms : int
        Maximum wait in milliseconds for a group to appear.

    Note
    ----
    The widget builds the coupon after the document loads, which takes several
    seconds, so reading groups immediately finds none and the whole page would
    be skipped. A page that genuinely has no coupon is not an error, so the wait
    is bounded and swallowed.
    """
    try:
        page.locator(EVENT_GROUP_SELECTOR).first.wait_for(
            state="attached", timeout=timeout_ms
        )
    except PlaywrightTimeoutError:
        return


def _capture_groups(
    page: Page,
    *,
    sport: str,
    source_url: str,
    competition: str,
) -> list[str]:
    """
    Mark and read every rendered event group of the open page.

    Parameters
    ----------
    page : Page
        Browser page showing a rendered coupon.
    sport : str
        Sport route slug the groups belong to.
    source_url : str
        URL the groups were rendered for.
    competition : str
        Competition name to record when a group header does not name one.

    Returns
    -------
    list[str]
        One wrapper per event group, carrying the capture metadata.
    """
    meta = {
        "sport": sport,
        "source": source_url,
        "competition": competition,
        "group": GROUP_ATTRIBUTE,
        "sportAttribute": SPORT_ATTRIBUTE,
        "sourceAttribute": SOURCE_ATTRIBUTE,
        "competitionAttribute": COMPETITION_ATTRIBUTE,
    }
    marked = page.locator(EVENT_GROUP_SELECTOR).evaluate_all(MARK_GROUPS_SCRIPT, meta)
    return list(marked)


def _expand_groups(page: Page) -> None:
    """
    Materialize the events of every collapsed competition group.

    Parameters
    ----------
    page : Page
        Browser page to hydrate.

    Note
    ----
    Sportium renders a competition's event rows only after its header is
    activated, so an untouched page yields a handful of events even when it
    lists dozens of competitions. Scrolling does not hydrate them; each round
    reports how many headers still lack a row container, and rounds repeat until
    none are left.
    """
    page.wait_for_timeout(RENDER_PAUSE_MS)
    for _ in range(EXPAND_ROUNDS):
        if page.evaluate(EXPAND_GROUPS_SCRIPT) == 0:
            return
        page.wait_for_timeout(EXPAND_PAUSE_MS)


def _competition_name(page: Page) -> str:
    """
    Read a competition name from the open page.

    Parameters
    ----------
    page : Page
        Browser page to read.

    Returns
    -------
    str
        Competition named by the page subtitle or the first group header, else
        empty.

    Note
    ----
    A competition route names the competition in the page subtitle, while a
    sport route names each competition in its own group header. The subtitle is
    read first because it is the only one of the two that exists on a
    competition route.
    """
    subtitle = _first_text(page, PAGE_SUBTITLE_SELECTOR)
    if subtitle:
        return subtitle
    return _first_text(page, COMPETITION_SELECTOR)


def _first_text(page: Page, selector: str) -> str:
    """
    Read the trimmed text of the first element matching a selector.

    Parameters
    ----------
    page : Page
        Browser page to read.
    selector : str
        CSS selector to match.

    Returns
    -------
    str
        Text of the first match, or an empty string when nothing matches.
    """
    node = page.locator(selector)
    return node.first.inner_text().strip() if node.count() else ""


def _discover_sport_slugs(page: Page) -> list[str]:
    """
    Read the sport slugs advertised by the page navigation.

    Parameters
    ----------
    page : Page
        Browser page holding the navigation.

    Returns
    -------
    list[str]
        Unique sport route slugs in navigation order.
    """
    slugs = page.locator(SPORT_ITEM_SELECTOR).evaluate_all(
        """(nodes, prefix) => [...new Set(nodes
            .map(node => (node.getAttribute('data-testid') || '').slice(prefix.length))
            .filter(slug => slug && slug !== 'all'))]""",
        SPORT_ITEM_PREFIX,
    )
    return list(slugs)


def _discover_competition_routes(page: Page) -> list[tuple[str, str]]:
    """
    Read the competition routes linked from the current page.

    Parameters
    ----------
    page : Page
        Browser page holding competition links.

    Returns
    -------
    list[tuple[str, str]]
        Unique sport slug and root-relative route pairs in link order.
    """
    hrefs = page.locator(COMPETITION_LINK_SELECTOR).evaluate_all(
        """nodes => [...new Set(nodes
            .map(node => node.getAttribute('href'))
            .filter(href => href))]"""
    )
    routes = (_route_of(href) for href in hrefs)
    return [route for route in routes if route is not None]


def _route_of(href: str) -> tuple[str, str] | None:
    """
    Split a competition link into its sport slug and route.

    Parameters
    ----------
    href : str
        Link target discovered on the page.

    Returns
    -------
    tuple[str, str] or None
        Sport slug and root-relative route, or None for another kind of link.

    Note
    ----
    Anything that is not a per-sport competition route is dropped, which keeps
    unrelated navigation links out of the crawl.
    """
    path = urlparse(href).path
    if SPORT_PATH_SEGMENT not in path or COMPETITION_PATH_SEGMENT not in path:
        return None
    sport = path.split(SPORT_PATH_SEGMENT, 1)[1].split("/", 1)[0]
    if not sport:
        return None
    return sport, path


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
    Dismiss the cookie notice when it is covering the page.

    Parameters
    ----------
    page : Page
        Browser page to clear.
    """
    for label in CONSENT_BUTTON_LABELS:
        if _click_first_button(page, label):
            return


def _click_first_button(page: Page, label: str) -> bool:
    """
    Click the first button carrying a label.

    Parameters
    ----------
    page : Page
        Browser page holding the button.
    label : str
        Accessible button name to match.

    Returns
    -------
    bool
        True when a matching button was found and clicked.
    """
    button = page.get_by_role("button", name=label, exact=False)
    if not button.count():
        return False
    try:
        button.first.click(timeout=CONSENT_CLICK_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        return False
    return True


def _wrap_groups(parts: list[str]) -> str:
    """
    Combine marked event groups into one capture document.

    Parameters
    ----------
    parts : list[str]
        Marked event group wrappers.

    Returns
    -------
    str
        HTML document holding every captured group.
    """
    return (
        '<!doctype html><html lang="es"><head><meta charset="utf-8">'
        "<title>Sportium captured event groups</title></head><body>"
        + "\n".join(parts)
        + "</body></html>"
    )


# What: JavaScript that clones each rendered event group into a wrapper.
# Business rule: Every captured group carries the sport, page, and competition it
# came from, so the parser never has to re-derive them from a URL.
# Format: JavaScript function source passed to a Playwright element evaluation.
MARK_GROUPS_SCRIPT = """
(nodes, meta) => nodes.map(node => {
    const wrapper = document.createElement('div');
    wrapper.setAttribute(meta.group, '');
    wrapper.setAttribute(meta.sportAttribute, meta.sport);
    wrapper.setAttribute(meta.sourceAttribute, meta.source);
    wrapper.setAttribute(meta.competitionAttribute, meta.competition);
    wrapper.appendChild(node.cloneNode(true));
    return wrapper.outerHTML;
})
"""

# What: JavaScript that activates every collapsed competition group header.
# Business rule: A competition's event rows only exist after its header is
# activated, so expansion is what turns a highlights page into a full coupon.
# Format: JavaScript function source passed to a page evaluation, returning the
# number of headers it activated.
EXPAND_GROUPS_SCRIPT = """
() => {
    const groups = Array.from(document.querySelectorAll('[data-testid="ta-EventListGroup"]'));
    let activated = 0;
    for (const group of groups) {
        if (group.querySelector('[data-testid="ta-EventListItems"]')) continue;
        const header = group.querySelector('[data-testid="ta-EventListGroup-GroupHeader"]');
        if (!header) continue;
        header.scrollIntoView({block: 'center'});
        header.click();
        activated++;
    }
    return activated;
}
"""
