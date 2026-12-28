"""Read-only Playwright capture of Winamax's public sportsbook pages.

Winamax renders its sportsbook with a client-side widget whose coupon only
exists in the DOM, so this capture stops at the raw HTML checkpoint: it renders
each configured sport listing, marks every event card with the sport and page it
came from, and saves the combined markup. Parsing and storage are a later step
that reads the file this module returns.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import BrowserContext, Error as PlaywrightError, Page
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from ...common_functions.browser import IMAGE_FREE_ARGUMENTS
from ...common_functions.constants import DEFAULT_TIMEOUT_MS, USER_AGENT
from .errors import WinamaxError
from .parser import (
    CARD_SELECTOR,
    GROUP_ATTRIBUTE,
    SOURCE_ATTRIBUTE,
    SPORT_ATTRIBUTE,
)
from .storage import save_raw_html

# What: Winamax public site root.
# Use case: Relative routes discovered in the page are resolved against it.
# Format: Absolute HTTPS origin without a trailing slash.
BASE_URL = "https://www.winamax.es"

# What: Winamax public sportsbook entry page.
# Business rule: Default source URL recorded for a capture that did not record
# one of its own, and the page the sport navigation is discovered from.
# Format: Absolute HTTPS URL.
DEFAULT_URL = f"{BASE_URL}/apuestas-deportivas"

# What: Times the sportsbook hub is opened before the capture fails.
# Business rule: Every sport is discovered there, so one interrupted load must
# not cost the whole provider.
# Units: Count of attempts.
HUB_ATTEMPTS = 3

# What: Longest wait for the betting application to start on a page.
# Business rule: The application is several megabytes, and a busy computer needs
# over a minute to load it; giving up earlier looks like a page without matches.
# Units: Milliseconds.
APPLICATION_START_TIMEOUT_MS = 90_000

# What: Path prefix of the public per-sport routes.
# Business rule: The site advertises a sport as this prefix followed by its
# numeric route id, which is what both discovery and the listing walk rely on.
# Format: Absolute path prefix without a trailing slash.
SPORT_PATH_PREFIX = "/apuestas-deportivas/sports"

# What: Path template of a public sport listing.
# Use case: Builds the page a discovered sport is captured from.
# Format: Format string taking the numeric route sport id.
SPORT_LISTING_PATH_TEMPLATE = f"{SPORT_PATH_PREFIX}/{{sport}}"

# What: CSS selector for the sport route links of the site navigation.
# Business rule: Sport ids are read from the rendered navigation instead of a
# hard-coded list, so a sport that is added or renamed is picked up on the next
# run without a code change.
# Format: CSS attribute-prefix selector.
SPORT_NAV_SELECTOR = f'a[href^="{SPORT_PATH_PREFIX}/"]'

# What: Navigation route ids that are not sports.
# Business rule: The navigation also advertises promotional hubs (Supercuotas,
# Especiales, PolÃ­tica) whose cards repeat matches already filed under their own
# sport, so capturing them would file a quote under a hub id instead of a sport.
# Format: Set of numeric route id strings.
EXCLUDED_SPORT_IDS = {"100000", "18", "99990"}

# What: Locale asked of the captured browser.
# Business rule: Market labels and page text must match the Spanish market the
# quotes describe.
# Format: BCP 47 language tag.
CAPTURE_LOCALE = "es-ES"

# What: Timezone asked of the captured browser.
# Business rule: Kickoff labels are read from the page, so the browser must use
# the same civil time the provider displays.
# Format: IANA time zone identifier.
CAPTURE_TIMEZONE = "Europe/Madrid"

# What: Viewport asked of the captured browser.
# Business rule: The coupon is a virtualized list, so a tall viewport renders
# more cards per round and shortens the scroll walk.
# Format: Mapping of CSS pixel width and height.
CAPTURE_VIEWPORT = {"width": 1440, "height": 4200}

# What: Button labels that dismiss the cookie notice.
# Business rule: The notice covers the coupon until it is accepted, so every
# captured page is cleared of it first.
# Format: Ordered tuple of exact Spanish button labels.
CONSENT_BUTTON_LABELS = ("Aceptar todo", "Aceptar todas", "Aceptar")

# What: Timeout for clicking a single consent button.
# Business rule: An absent or covered button must not stall the whole capture.
# Units: Milliseconds.
CONSENT_BUTTON_TIMEOUT_MS = 3_000

# What: Timeout for a listing page's event cards to finish rendering.
# Business rule: A listing with events settles in a few seconds, so this bounds
# only the pages that genuinely have no coupon; a much longer wait would delay
# every sport that is out of season.
# Units: Milliseconds.
CARD_RENDER_TIMEOUT_MS = 18_000

# What: Interval between checks that a listing's cards have finished rendering.
# Business rule: Cards arrive in batches, so the count is polled until it stops
# growing rather than read once.
# Units: Milliseconds.
CARD_RENDER_POLL_MS = 1_500

# What: Fraction of the viewport height scrolled per capture round.
# Business rule: Only the cards near the fold exist in the DOM, so the page has
# to be walked down in steps small enough to keep each card rendered once.
# Units: Fraction of the browser viewport height.
SCROLL_STEP_FRACTION = 0.9

# What: Pause after scrolling one capture round.
# Business rule: The widget renders the newly visible cards only after the
# scroll has settled, so each round needs a moment before it is read.
# Units: Milliseconds.
SCROLL_PAUSE_MS = 700

# What: Greatest number of scroll rounds used on one listing.
# Business rule: A listing is finished as soon as the page can no longer scroll,
# so this bound only stops a page that keeps growing; the richest sports need far
# more rounds than the first screen suggests, which is why it is generous.
# Units: Count of rounds.
SCROLL_ROUNDS = 150


class WinamaxScrapeError(WinamaxError):
    """A live capture failed or returned no trustworthy HTML."""


def scrape_winamax(
    *,
    data_dir: Path,
    headless: bool = True,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str = DEFAULT_URL,
    homepage_only: bool = False,
) -> tuple[Path, str]:
    """
    Capture public Winamax sport listings and save the raw HTML.

    Parameters
    ----------
    data_dir : Path
        Root directory for raw captures.
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        Source URL recorded for a capture that did not record one.
    homepage_only : bool
        Whether to capture only the highlighted hub instead of every sport.

    Returns
    -------
    tuple[Path, str]
        Saved raw HTML path and the source URL recorded for the capture.

    Raises
    ------
    WinamaxScrapeError
        If the live capture cannot produce trustworthy HTML.
    """
    captured_at = datetime.now(timezone.utc)
    html = _capture_html(headless=headless, timeout_ms=timeout_ms, homepage_only=homepage_only)
    raw_path = save_raw_html(data_dir, html, captured_at)
    return raw_path, url


def _capture_html(*, headless: bool, timeout_ms: int, homepage_only: bool) -> str:
    """
    Render the configured Winamax pages in a fresh browser.

    Parameters
    ----------
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    homepage_only : bool
        Whether to capture only the highlighted hub instead of every sport.

    Returns
    -------
    str
        Combined rendered HTML marking every captured event card.

    Raises
    ------
    WinamaxScrapeError
        If no configured page renders any event card.
    """
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless, args=IMAGE_FREE_ARGUMENTS)
        try:
            context = browser.new_context(
                locale=CAPTURE_LOCALE,
                timezone_id=CAPTURE_TIMEZONE,
                user_agent=USER_AGENT,
                viewport=CAPTURE_VIEWPORT,
            )
            return _capture_listings(context, timeout_ms, homepage_only)
        finally:
            browser.close()


def _capture_listings(context: BrowserContext, timeout_ms: int, homepage_only: bool) -> str:
    """
    Capture the hub or the listing of every discovered sport.

    Parameters
    ----------
    context : BrowserContext
        Browser context the listing pages are created in.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    homepage_only : bool
        Whether to capture only the highlighted hub instead of every sport.

    Returns
    -------
    str
        Combined rendered HTML marking every captured event card.

    Raises
    ------
    WinamaxScrapeError
        If the hub renders no sport navigation, or no configured page renders
        any event card.

    Note
    ----
    The hub lists a mix of competitions, so a card captured from it cannot be
    attributed to one sport and is recorded without one; walking the per-sport
    listings, which the default does, is what attributes every quote exactly.
    """
    parts: list[str] = []
    if homepage_only:
        parts.extend(_capture_target(context, DEFAULT_URL, "", timeout_ms))
    else:
        for sport in _discover_sport_ids(context, timeout_ms):
            url = f"{BASE_URL}{SPORT_LISTING_PATH_TEMPLATE.format(sport=sport)}"
            parts.extend(_capture_target(context, url, sport, timeout_ms))
    if not parts:
        raise WinamaxScrapeError("No event cards were rendered on any captured page")
    return _wrap_cards(parts)


def _discover_sport_ids(context: BrowserContext, timeout_ms: int) -> list[str]:
    """
    Read the sport route ids the site navigation advertises.

    Parameters
    ----------
    context : BrowserContext
        Browser context the hub page is created in.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    list[str]
        Discovered sport route ids, promotional hubs excluded.

    Raises
    ------
    WinamaxScrapeError
        If the hub does not load or renders no sport navigation.

    Note
    ----
    Reading the ids from the rendered navigation rather than a stored list is
    what keeps the walk following the site whenever a sport is added or renamed.
    """
    page = context.new_page()
    page.set_default_timeout(timeout_ms)
    try:
        ids = _open_hub(page, timeout_ms)
    finally:
        page.close()
    discovered = [sport for sport in ids if sport not in EXCLUDED_SPORT_IDS]
    if not discovered:
        raise WinamaxScrapeError("No sport navigation was rendered on the sportsbook hub")
    return discovered


def _open_hub(page: Page, timeout_ms: int) -> list[str]:
    """
    Open the sportsbook hub until it shows its sport navigation.

    Parameters
    ----------
    page : Page
        Browser page to navigate.
    timeout_ms : int
        Maximum wait in milliseconds for one navigation.

    Returns
    -------
    list[str]
        Numeric route ids advertised by the navigation, empty when it never
        rendered.

    Raises
    ------
    WinamaxScrapeError
        If the hub never answered.

    Note
    ----
    Another attempt reuses the application files the earlier one downloaded, so
    it succeeds where the first one ran out of time.
    """
    answered = False
    for _ in range(HUB_ATTEMPTS):
        if not _goto(page, DEFAULT_URL, timeout_ms):
            continue
        answered = True
        ids = _read_sport_navigation(page)
        if ids:
            return ids
    if not answered:
        raise WinamaxScrapeError(f"Winamax sportsbook hub page did not load: {DEFAULT_URL}")
    return []


def _read_sport_navigation(page: Page) -> list[str]:
    """
    Read the sport route ids the open page advertises.

    Parameters
    ----------
    page : Page
        Browser page holding the navigation.

    Returns
    -------
    list[str]
        Numeric route ids advertised by the navigation, in page order.
    """
    _accept_consent(page)
    _await_sport_navigation(page)
    return list(page.locator(SPORT_NAV_SELECTOR).evaluate_all(SPORT_IDS_SCRIPT))


def _await_sport_navigation(page: Page) -> None:
    """
    Wait for the sport navigation to render on the open page.

    Parameters
    ----------
    page : Page
        Browser page holding the navigation.

    Note
    ----
    The hub is a client-side widget, so the navigation does not exist in the
    first document and reading it immediately discovers no sport at all. A page
    without a sport navigation is not an error, so the wait is bounded and
    swallowed.
    """
    try:
        page.locator(SPORT_NAV_SELECTOR).first.wait_for(
            state="attached", timeout=APPLICATION_START_TIMEOUT_MS
        )
    except PlaywrightTimeoutError:
        return


def _capture_target(context: BrowserContext, url: str, sport: str, timeout_ms: int) -> list[str]:
    """
    Capture one rendered page of the sportsbook.

    Parameters
    ----------
    context : BrowserContext
        Browser context the page is created in.
    url : str
        Absolute page URL to capture.
    sport : str
        Route id of the sport the page lists, empty for a mixed page.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    list[str]
        One marked wrapper per captured event card.

    Note
    ----
    A page that is unavailable or slow is skipped instead of failing the
    capture, so one bad route cannot discard the rest of the run.
    """
    page = context.new_page()
    page.set_default_timeout(timeout_ms)
    try:
        if not _goto(page, url, timeout_ms):
            return []
        return _capture_rendered_cards(page, sport, timeout_ms)
    finally:
        page.close()


def _capture_rendered_cards(page: Page, sport: str, timeout_ms: int) -> list[str]:
    """
    Read the event cards of the page that is already open.

    Parameters
    ----------
    page : Page
        Browser page showing a rendered coupon.
    sport : str
        Numeric route id of the sport the cards belong to.
    timeout_ms : int
        Maximum wait in milliseconds for the coupon to render.

    Returns
    -------
    list[str]
        One marked wrapper per captured event card, empty when none rendered.

    Note
    ----
    The wait for cards only starts once the application runs, so a slow start is
    not mistaken for a sport without matches.
    """
    _accept_consent(page)
    _await_sport_navigation(page)
    if _await_cards(page, timeout_ms) == 0:
        return []
    return _marked_cards(page, sport=sport, source_url=page.url)


def _await_cards(page: Page, timeout_ms: int) -> int:
    """
    Wait until the coupon's rendered card count stops growing.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.
    timeout_ms : int
        Navigation budget, used only when it is tighter than the render budget.

    Returns
    -------
    int
        Number of cards present once rendering settled, zero when the page has
        no coupon.

    Note
    ----
    The widget builds the coupon after the document loads and adds cards in
    batches, so a single fixed sleep either reads a half-built coupon or wastes
    time on a sport with no events. Polling until the count stops growing adapts
    to both, and a page that never renders a card is not an error.
    """
    budget = min(timeout_ms, CARD_RENDER_TIMEOUT_MS)
    elapsed = 0
    previous = 0
    while elapsed < budget:
        count = page.locator(CARD_SELECTOR).count()
        if count > 0 and count == previous:
            return count
        previous = count
        page.wait_for_timeout(CARD_RENDER_POLL_MS)
        elapsed += CARD_RENDER_POLL_MS
    return previous


def _marked_cards(page: Page, *, sport: str, source_url: str) -> list[str]:
    """
    Walk the coupon down and mark every event card it renders.

    Parameters
    ----------
    page : Page
        Browser page showing a rendered coupon.
    sport : str
        Numeric route id of the sport the cards belong to.
    source_url : str
        URL the cards were rendered for.

    Returns
    -------
    list[str]
        One wrapper per event card, carrying the capture metadata.

    Note
    ----
    The coupon is a virtualized list, so cards below the fold do not exist in
    the DOM until the page scrolls; each round marks what is rendered and the
    walk stops when the page can no longer move.
    """
    meta = {
        "group": GROUP_ATTRIBUTE,
        "sportAttribute": SPORT_ATTRIBUTE,
        "sourceAttribute": SOURCE_ATTRIBUTE,
        "sport": sport,
        "source": source_url,
    }
    parts: list[str] = []
    seen: set[str] = set()
    for _ in range(SCROLL_ROUNDS):
        parts.extend(_fresh_cards(page, meta, seen))
        if not _scroll_page(page):
            break
        page.wait_for_timeout(SCROLL_PAUSE_MS)
    return parts


def _fresh_cards(page: Page, meta: dict[str, str], seen: set[str]) -> list[str]:
    """
    Mark the rendered event cards this run has not marked yet.

    Parameters
    ----------
    page : Page
        Browser page showing a rendered coupon.
    meta : dict[str, str]
        Capture metadata written onto every marked wrapper.
    seen : set[str]
        Test ids already marked by an earlier round.

    Returns
    -------
    list[str]
        Marked wrappers of the cards seen for the first time.
    """
    marked = page.locator(CARD_SELECTOR).evaluate_all(MARK_CARDS_SCRIPT, meta)
    fresh: list[str] = []
    for card_id, html in marked:
        if card_id in seen:
            continue
        seen.add(card_id)
        fresh.append(html)
    return fresh


def _scroll_page(page: Page) -> bool:
    """
    Scroll the open page one capture step.

    Parameters
    ----------
    page : Page
        Browser page to scroll.

    Returns
    -------
    bool
        True when the page moved, False when it has reached its end.
    """
    return bool(page.evaluate(SCROLL_SCRIPT))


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
    the pages it did reach. A document that is still loading when the time limit
    passes counts as open, because the callers wait for its content themselves.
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

    Note
    ----
    The click does not wait for a scheduled navigation: the consent script keeps
    a redirect pending long after the notice is gone, and waiting for it would
    report a failure for a button that was pressed.
    """
    button = page.get_by_role("button", name=label, exact=False)
    if not button.count():
        return False
    try:
        button.first.click(timeout=CONSENT_BUTTON_TIMEOUT_MS, no_wait_after=True)
    except PlaywrightTimeoutError:
        return False
    return True


def _wrap_cards(parts: list[str]) -> str:
    """
    Combine marked event cards into one capture document.

    Parameters
    ----------
    parts : list[str]
        Marked event card wrappers.

    Returns
    -------
    str
        HTML document holding every captured card.
    """
    return (
        '<!doctype html><html lang="es"><head><meta charset="utf-8">'
        "<title>Winamax captured event cards</title></head><body>"
        + "\n".join(parts)
        + "</body></html>"
    )


# What: JavaScript that clones each rendered event card into a marked wrapper.
# Business rule: Every captured card carries the sport and page it came from, so
# the parser never has to re-derive them from a URL.
# Format: JavaScript function source passed to a Playwright element evaluation,
# returning one test id and one wrapper per card.
MARK_CARDS_SCRIPT = """
(nodes, meta) => nodes.map(node => {
    const wrapper = document.createElement('div');
    wrapper.setAttribute(meta.group, '');
    wrapper.setAttribute(meta.sportAttribute, meta.sport);
    wrapper.setAttribute(meta.sourceAttribute, meta.source);
    wrapper.appendChild(node.cloneNode(true));
    return [node.getAttribute('data-testid'), wrapper.outerHTML];
})
"""

# What: JavaScript that scrolls the page one capture step.
# Business rule: The coupon is a virtualized list, so cards below the fold only
# exist in the DOM after the page has scrolled; the step is a fraction of the
# viewport height so no card is skipped between rounds.
# Format: JavaScript function source passed to a Playwright page evaluation,
# returning whether the page moved.
SCROLL_SCRIPT = f"""
() => {{
    const before = window.scrollY;
    window.scrollBy(0, window.innerHeight * {SCROLL_STEP_FRACTION});
    return window.scrollY > before;
}}
"""

# What: JavaScript that reads the sport route ids from the rendered navigation.
# Business rule: The walk follows whatever sport the site currently advertises;
# the competition routes share the same prefix and are dropped by requiring a
# route that ends after the sport id.
# Format: JavaScript function source passed to a Playwright element evaluation,
# returning one numeric route id per sport.
SPORT_IDS_SCRIPT = r"""
() => [...new Set(Array.from(
    document.querySelectorAll('a[href^="/apuestas-deportivas/sports/"]')
).map(node => (node.getAttribute('href') || '')
    .replace('/apuestas-deportivas/sports/', ''))
    .filter(value => /^\d+$/.test(value)))]
"""

