"""Read-only Playwright capture of Luckia's public pre-match coupons.

Luckia serves its sportsbook through SBTech's client-side HTML5 app on
``apuestas.luckia.es``, and the Spanish site embeds that app as the ``sbtechBC``
frame of each of its ``/apuestas/<sport>/`` pages. The sportsbook host answers a
plain HTTP client and a direct browser navigation with an access deny, while the
very same document is served normally when it is requested as that embedded
frame, so the capture opens the operator's own pages with the Chrome build
installed on the machine and reads the coupon the frame renders.

The app keeps its state in the frame's own router rather than in the page URL,
so a competition coupon cannot be reached by composing a URL for the parent
page. The walk therefore reads the app's own competition routes out of the
navigation the frame renders and points the frame at each of them in turn, then
reports the coupon the app itself produces.

Capturing stops at the HTML checkpoint: every row is written with the sport,
competition, and page it came from, and parsing plus storage are a later step
that reads the file this module returns.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from playwright.sync_api import BrowserContext, Frame, Page
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from ...common_functions.browser import IMAGE_FREE_ARGUMENTS
from ...common_functions.constants import DEFAULT_TIMEOUT_MS, USER_AGENT
from ...common_functions.sports import is_sport_of_interest
from .errors import LuckiaError
from .parser import (
    CATALOGUE_ATTRIBUTE,
    COMPETITION_ATTRIBUTE,
    GROUP_ATTRIBUTE,
    SOURCE_ATTRIBUTE,
    SPORT_ATTRIBUTE,
    resolve_sport,
)
from .storage import save_raw_html

# What: Luckia's public sportsbook landing page.
# Use case: Default navigation target for live captures; it renders the frame
# the whole walk is driven through and links every sport page of the site.
# Format: Absolute HTTPS URL.
DEFAULT_URL = "https://www.luckia.es/apuestas/"

# What: Origin every discovered route is resolved against.
# Use case: The site's own sport links are relative, so they are resolved here.
# Format: Absolute HTTPS origin without a trailing slash.
BASE_URL = "https://www.luckia.es"

# What: Same-origin path the parent page loads the sportsbook frame through.
# Business rule: The operator proxies the app through this path, and it is the
# only way to ask the app for a coupon the parent page has no link for.
# Format: Absolute path with a trailing slash.
SPORTSBOOK_DELEGATE_PATH = "/delegate/luckia/games/sb/"

# What: Browser build the capture launches.
# Business rule: The sportsbook host refuses the bundled headless Chromium build
# with an access deny, while the Chrome build installed on the machine is served
# the same public coupon a visitor sees; the capture therefore asks for that
# channel.
# Format: Playwright channel name.
BROWSER_CHANNEL = "chrome"

# What: Locale and timezone asked of the captured browser.
# Business rule: Market labels and kickoff labels must match the Spanish market
# the quotes describe.
# Format: Dict of Playwright browser-context options.
CAPTURE_CONTEXT_SETTINGS = {"locale": "es-ES", "timezone_id": "Europe/Madrid"}

# What: Viewport asked of the captured browser.
# Business rule: The coupon renders its grid and its sidebar only at a desktop
# width, and the frame is lazy, so the viewport must be tall enough to bring it
# into view.
# Format: Dict with the pixel width and height of the page.
COUPON_VIEWPORT = {"width": 1440, "height": 1600}

# What: CSS selector for the frame the sportsbook app renders in.
# Business rule: The operator embeds the app in exactly one frame per sport
# page, and that frame is the only surface a coupon is read from.
# Format: CSS element-and-id selector.
SPORTSBOOK_FRAME_SELECTOR = "iframe#sbtechBC"

# What: Fragment of the frame URL that identifies the sportsbook document.
# Business rule: The frame is cross-origin by design, so it is found by the host
# of the document the app served rather than by its markup.
# Format: Lowercase host fragment.
SPORTSBOOK_HOST_MARKER = "apuestas.luckia.es"

# What: Marker the rendered sportsbook document always carries.
# Business rule: The app builds its coupon into this container only after it has
# booted, so the marker distinguishes a rendered coupon from a challenge, an
# access deny, or an empty shell.
# Format: Lowercase markup token.
COUPON_MARKER = "psk-events"

# What: Pattern of a sport page route of the Spanish site.
# Business rule: Every sport of the operator is a landing page of this shape, so
# the sport list is discovered from the site rather than hard-coded.
# Format: Regular expression with the named group slug.
SPORT_PAGE_PATTERN = re.compile(r"^/apuestas/(?P<slug>[a-z0-9-]+)/$")

# What: Sport pages that hold no public pre-match coupon.
# Business rule: A live page publishes in-play events and a results page
# publishes no price at all, so neither is a pre-match coupon surface.
# Format: Frozen set of lowercase provider route slugs.
EXCLUDED_SPORT_SLUGS = frozenset({"en-vivo", "resultados"})

# What: Pattern of a sportsbook route that ends in a node identifier.
# Business rule: The app addresses a sport hub and a competition by the number
# that closes its route, and the slugs before it vary between the operator's
# pages and the app's own menu, so two routes are compared by that number.
# Format: Regular expression with the named group node.
NODE_ROUTE_PATTERN = re.compile(r"apuestas/(?:[a-z0-9-]+/)+?(?P<node>\d+)/")

# What: Navigation slug the app gives a single event.
# Business rule: The app publishes one link per event as well as one per
# competition, and an event is not a competition, so its links are not walked.
# Format: Lowercase route slug.
EVENT_ROUTE_SLUG = "eventos"

# What: Greatest number of competitions one sport contributes.
# Business rule: A sport can list hundreds of competitions and the sportsbook
# host rate-limits repeated requests, so the walk reads the first few
# competitions of each sport rather than every one of them.
# Units: Count of competitions.
MAX_COMPETITIONS_PER_SPORT = 2

# What: Settling time after a coupon frame reports its first render.
# Business rule: The app adds coupon batches after its container appears, so a
# short settle is cheaper than a long wait without reading a half-built grid.
# Units: Milliseconds.
COUPON_SETTLE_MS = 6_000

# What: Interval between checks that the coupon frame has rendered.
# Business rule: The app boots asynchronously after its document loads, so the
# frame is polled instead of being read once.
# Units: Milliseconds.
COUPON_POLL_MS = 1_500

# What: Rest between two coupon loads.
# Business rule: The sportsbook host answers a burst of coupon requests with
# HTTP 429, so the walk paces itself instead of racing the operator's limiter.
# Units: Milliseconds.
PAGE_PAUSE_MS = 8_000

# What: Rest taken when the sportsbook host refuses a coupon.
# Business rule: A refusal is the limiter's answer rather than a missing coupon,
# so the walk backs off before asking for that coupon again.
# Units: Milliseconds.
REFUSAL_BACKOFF_MS = 60_000

# What: Greatest time one attempt at a coupon waits for the app to render it.
# Business rule: The app renders a coupon within seconds of its document
# loading, so an attempt that waits this long is waiting on a refusal and
# another attempt, after a backoff, is what actually helps.
# Units: Milliseconds.
COUPON_RENDER_BUDGET_MS = 25_000

# What: Greatest number of times one coupon is asked for.
# Business rule: One backoff covers a limiter window, and a coupon still refused
# after this many attempts is left out so the remaining sports are reached.
# Units: Count of attempts.
MAX_ATTEMPTS = 2


class LuckiaScrapeError(LuckiaError):
    """A live capture failed or returned no trustworthy HTML."""


class CompetitionRoute(NamedTuple):
    """
    One competition route the sportsbook app publishes.

    Parameters
    ----------
    uri : str
        Absolute sportsbook route of the competition.
    label : str
        Competition name as the app's own navigation renders it.
    """

    uri: str
    label: str


class CouponRead(NamedTuple):
    """
    One coupon as the sportsbook app rendered it.

    Parameters
    ----------
    rows : list[str]
        Marked event-row documents, in render order.
    catalogue : dict[str, str]
        Market label per bet-type identifier, from the coupon's own selector.
    routes : dict[str, list[CompetitionRoute]]
        Competition routes per provider sport slug, from the coupon's own
        navigation, each with the label that navigation gives it.
    menu : frozenset[str]
        Node identifiers the app's own sport menu lists, empty when unread.
    node : str
        Node identifier of the coupon the app served, empty for its home page.
    """

    rows: list[str]
    catalogue: dict[str, str]
    routes: dict[str, list[CompetitionRoute]]
    menu: frozenset[str] = frozenset()
    node: str = ""


def scrape_luckia(
    *,
    data_dir: Path,
    headless: bool = True,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str = DEFAULT_URL,
) -> tuple[Path, str]:
    """
    Capture the public Luckia pre-match coupons and save the raw HTML.

    Parameters
    ----------
    data_dir : Path
        Root directory for raw captures.
    headless : bool
        Whether the browser runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        Luckia landing page the sport pages are discovered from.

    Returns
    -------
    tuple[Path, str]
        Saved raw HTML path and the landing page the capture started from.

    Raises
    ------
    LuckiaScrapeError
        If the landing page cannot be opened or no sport yields a coupon.

    Note
    ----
    The capture stops at the HTML checkpoint. Parsing and storage are a later
    step that reads the returned file.
    """
    captured_at = datetime.now(timezone.utc)
    html = _capture_html(headless=headless, timeout_ms=timeout_ms, url=url)
    raw_path = save_raw_html(data_dir, html, captured_at)
    return raw_path, url


def _capture_html(*, headless: bool, timeout_ms: int, url: str) -> str:
    """
    Render every discoverable sport coupon and combine the rows they show.

    Parameters
    ----------
    headless : bool
        Whether the browser runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        Luckia landing page the sport pages are discovered from.

    Returns
    -------
    str
        HTML document holding every captured event row.

    Raises
    ------
    LuckiaScrapeError
        If the landing page cannot be opened or no sport yields a coupon.
    """
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=headless, channel=BROWSER_CHANNEL, args=IMAGE_FREE_ARGUMENTS
        )
        try:
            context = browser.new_context(
                user_agent=USER_AGENT,
                viewport=COUPON_VIEWPORT,
                **CAPTURE_CONTEXT_SETTINGS,
            )
            return _capture_walk(context, url, timeout_ms)
        finally:
            browser.close()


def _capture_walk(context: BrowserContext, url: str, timeout_ms: int) -> str:
    """
    Drive the sportsbook through every sport page and capture each coupon.

    Parameters
    ----------
    context : BrowserContext
        Browser context the capture pages are created in.
    url : str
        Luckia landing page the sport pages are discovered from.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    str
        HTML document holding every captured event row.

    Raises
    ------
    LuckiaScrapeError
        If the landing page cannot be opened, renders no sport page, or no sport
        coupon holds a market the capture can attribute.
    """
    page = context.new_page()
    page.set_default_timeout(timeout_ms)
    try:
        sport_pages = _opened_sport_pages(page, url, timeout_ms)
        walk = CouponWalk(page, timeout_ms)
        for slug, sport_url in sport_pages:
            walk.capture_sport(slug, sport_url)
        walk.capture_remaining_sports({resolve_sport(slug) for slug, _ in sport_pages})
    finally:
        page.close()
    return _captured_document(walk)


def _opened_sport_pages(page: Page, url: str, timeout_ms: int) -> list[tuple[str, str]]:
    """
    Open the landing page and read the sport pages it links to.

    Parameters
    ----------
    page : Page
        Browser page to navigate and read.
    url : str
        Luckia landing page the sport pages are discovered from.
    timeout_ms : int
        Maximum wait in milliseconds for the navigation.

    Returns
    -------
    list[tuple[str, str]]
        Pairs of provider sport slug and absolute page URL, in page order.

    Raises
    ------
    LuckiaScrapeError
        If the landing page cannot be opened or links no sport page.
    """
    if not _goto(page, url, timeout_ms):
        raise LuckiaScrapeError(f"Luckia landing page did not load: {url}")
    sport_pages = _sport_pages(page)
    if not sport_pages:
        raise LuckiaScrapeError(f"No sport page was discovered on {url}")
    return sport_pages


def _captured_document(walk: CouponWalk) -> str:
    """
    Combine the coupons one walk captured into a single capture document.

    Parameters
    ----------
    walk : CouponWalk
        Walk whose coupons are written out.

    Returns
    -------
    str
        HTML document holding every captured event row.

    Raises
    ------
    LuckiaScrapeError
        If the walk captured no coupon at all.
    """
    if not walk.parts:
        raise LuckiaScrapeError(
            "No sport coupon rendered a market with a provider identity. Every "
            "public coupon was refused, empty, or held only markets this "
            "capture does not model."
        )
    return _wrap_parts(walk.catalogue, walk.parts)


class CouponWalk:
    """
    Capture one coupon of every sport the landing page links to.

    Parameters
    ----------
    page : Page
        Browser page the walk drives.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Note
    ----
    The sportsbook app routes through frame state rather than the page URL, so
    every coupon is reached by pointing the operator's own frame at a route the
    app itself published, and each coupon is read as the DOM it produced.
    """

    def __init__(self, page: Page, timeout_ms: int) -> None:
        self._page = page
        self._timeout_ms = timeout_ms
        self._parts: list[str] = []
        self._catalogue: dict[str, str] = {}
        self._routes: dict[str, list[CompetitionRoute]] = {}
        self._menu: set[str] = set()
        self._captured_nodes: set[str] = set()

    @property
    def parts(self) -> list[str]:
        """
        Read the marked coupons this walk captured.

        Returns
        -------
        list[str]
            One marked coupon document per captured coupon, in visit order.
        """
        return self._parts

    @property
    def catalogue(self) -> dict[str, str]:
        """
        Read the market labels the captured coupons declared.

        Returns
        -------
        dict[str, str]
            Market label per bet-type identifier.
        """
        return self._catalogue

    def capture_sport(self, slug: str, sport_url: str) -> None:
        """
        Open one sport page and capture its hub coupon and its competitions.

        Parameters
        ----------
        slug : str
            Provider sport page slug, such as ``tenis``.
        sport_url : str
            Absolute URL of the sport page to open.

        Note
        ----
        Competition routes are learned from every coupon's own sidebar, so a
        sport whose page never rendered is still walked once another sport has
        published its routes. A sport the parser drops, and a page whose hub the
        app does not list, are left before a coupon is asked for, so neither
        spends a request or the rest that follows one.
        """
        if not is_sport_of_interest(resolve_sport(slug)):
            return
        if not _goto(self._page, sport_url, self._timeout_ms):
            return
        if self._is_unlisted(resolve_sport(slug)):
            return
        self._capture_current(slug, "", "")
        self.capture_competitions(resolve_sport(slug))
        self._page.wait_for_timeout(PAGE_PAUSE_MS)

    def _is_unlisted(self, sport: str) -> bool:
        """
        Tell whether the open sport page embeds a hub the app does not have.

        Parameters
        ----------
        sport : str
            Normalized sport identifier of the open page.

        Returns
        -------
        bool
            True when the app's menu lists neither the hub nor a competition.

        Note
        ----
        The site keeps pages for sports that are out of season, and the app
        answers their hubs with its home page or an empty coupon. While the menu
        or the page's own hub is unknown, the page is walked as usual.
        """
        if not self._menu or self._routes.get(sport):
            return False
        nodes = _page_nodes(self._page)
        return bool(nodes) and nodes.isdisjoint(self._menu)

    def capture_competitions(self, sport: str) -> None:
        """
        Capture the first competitions the sidebar published for one sport.

        Parameters
        ----------
        sport : str
            Normalized sport identifier whose competitions are walked.

        Note
        ----
        A sport page can embed one competition as its hub, as boxing does, and
        that competition is not asked for a second time.
        """
        for route in self._routes.get(sport, [])[:MAX_COMPETITIONS_PER_SPORT]:
            if _route_node(route.uri) in self._captured_nodes:
                continue
            self._capture_current(sport, route.uri, route.label)

    def capture_remaining_sports(self, walked: set[str]) -> None:
        """
        Capture the competitions of every sport the site links no page for.

        Parameters
        ----------
        walked : set[str]
            Normalized sports already captured through their own page.

        Note
        ----
        The sportsbook lists a few sports, such as darts, that the marketing site
        publishes no landing page for; their competitions are still reachable
        from the routes the app itself put in the sidebar. No coupon is asked for
        after the last of them, so the walk ends without another rest.
        """
        for sport in sorted(self._routes):
            if sport in walked or sport == EVENT_ROUTE_SLUG:
                continue
            if is_sport_of_interest(sport):
                self.capture_competitions(sport)

    def _capture_current(self, slug: str, route: str, competition: str) -> bool:
        """
        Capture the coupon one route names, backing off when it is refused.

        Parameters
        ----------
        slug : str
            Provider sport page slug the coupon is attributed to.
        route : str
            Competition route to point the frame at; empty for a sport hub.
        competition : str
            Competition label to record for rows that name none themselves.

        Returns
        -------
        bool
            True when the coupon rendered at least one market row.
        """
        for attempt in range(MAX_ATTEMPTS):
            _point_frame(self._page, route)
            read = _read_coupon(
                self._page,
                slug,
                route,
                competition,
                min(self._timeout_ms, COUPON_RENDER_BUDGET_MS),
            )
            if read is not None:
                self._absorb(read)
                self._parts.extend(read.rows)
                return bool(read.rows)
            if attempt + 1 < MAX_ATTEMPTS:
                self._page.wait_for_timeout(REFUSAL_BACKOFF_MS)
        return False

    def _absorb(self, read: CouponRead) -> None:
        """
        Add one coupon's discoveries to the walk's accumulated ones.

        Parameters
        ----------
        read : CouponRead
            Coupon the app rendered.
        """
        for bet_type, label in read.catalogue.items():
            self._catalogue.setdefault(bet_type, label)
        self._menu.update(read.menu)
        if read.rows and read.node:
            self._captured_nodes.add(read.node)
        for slug, routes in read.routes.items():
            if slug == EVENT_ROUTE_SLUG:
                continue
            known = self._routes.setdefault(resolve_sport(slug), [])
            known.extend(route for route in routes if route not in known)


def _read_coupon(
    page: Page,
    slug: str,
    route: str,
    competition: str,
    timeout_ms: int,
) -> CouponRead | None:
    """
    Wait for the sportsbook frame to render one coupon and mark its rows.

    Parameters
    ----------
    page : Page
        Browser page that embeds the app.
    slug : str
        Provider sport page slug the coupon is attributed to.
    route : str
        Competition route the frame was pointed at; empty for a sport hub.
    competition : str
        Competition label to record for rows that name none themselves.
    timeout_ms : int
        Maximum wait in milliseconds for the frame to render.

    Returns
    -------
    CouponRead or None
        The coupon the app rendered, or None when the app never rendered one.

    Note
    ----
    An access deny, a challenge, and a frame that never boots all look the same
    from the parent page, so they are reported as one unreadable coupon; an
    empty coupon is still a coupon and is reported as such.
    """
    elapsed = 0.0
    while elapsed < timeout_ms:
        frame = _rendered_frame(page, route)
        if frame is not None:
            page.wait_for_timeout(COUPON_SETTLE_MS)
            return _mark_coupon(frame, slug, route, competition)
        page.wait_for_timeout(COUPON_POLL_MS)
        elapsed += COUPON_POLL_MS
    return None


def _rendered_frame(page: Page, route: str) -> Frame | None:
    """
    Find the sportsbook frame once it shows the coupon that was asked for.

    Parameters
    ----------
    page : Page
        Browser page that embeds the app.
    route : str
        Competition route the frame was pointed at; empty accepts any coupon.

    Returns
    -------
    Frame or None
        The frame holding the rendered coupon, or None while it is still to be
        served or is still serving another coupon.
    """
    wanted = route.split("?")[0]
    for frame in page.frames:
        if SPORTSBOOK_HOST_MARKER not in frame.url:
            continue
        if wanted and wanted not in frame.url:
            continue
        if COUPON_MARKER in _frame_text(frame):
            return frame
    return None


def _mark_coupon(frame: Frame, slug: str, route: str, competition: str) -> CouponRead | None:
    """
    Mark every market row of the coupon one frame currently renders.

    Parameters
    ----------
    frame : Frame
        Sportsbook frame holding the rendered coupon.
    slug : str
        Provider sport page slug the coupon is attributed to.
    route : str
        Competition route the frame was pointed at; empty for a sport hub.
    competition : str
        Competition label to record for rows that name none themselves.

    Returns
    -------
    CouponRead or None
        The marked coupon, or None when the frame navigated away while its rows
        were being read.
    """
    meta = {
        "sport": slug,
        "source": f"{BASE_URL}{route}" if route else frame.url,
        "competition": competition,
        "group": GROUP_ATTRIBUTE,
        "sportAttribute": SPORT_ATTRIBUTE,
        "sourceAttribute": SOURCE_ATTRIBUTE,
        "competitionAttribute": COMPETITION_ATTRIBUTE,
    }
    try:
        payload = frame.evaluate(MARK_COUPON_SCRIPT, meta)
    except PlaywrightError:
        return None
    return CouponRead(
        rows=list(payload.get("rows") or []),
        catalogue=dict(payload.get("catalogue") or {}),
        routes={
            slug: [CompetitionRoute(uri=item[0], label=item[1]) for item in routes]
            for slug, routes in (payload.get("routes") or {}).items()
        },
        menu=frozenset(filter(None, map(_route_node, payload.get("menu") or []))),
        node=_route_node(frame.url),
    )


def _route_node(route: str) -> str:
    """
    Read the node identifier that closes one sportsbook route.

    Parameters
    ----------
    route : str
        Sportsbook route or absolute URL.

    Returns
    -------
    str
        Node identifier, or an empty string when the route names none.
    """
    match = NODE_ROUTE_PATTERN.search(route)
    return match.group("node") if match else ""


def _page_nodes(page: Page) -> set[str]:
    """
    Read the hub identifiers the open sport page declares.

    Parameters
    ----------
    page : Page
        Sport page that embeds the app.

    Returns
    -------
    set[str]
        Node identifiers, empty when the page declares none or is unreadable.
    """
    try:
        html = page.content()
    except PlaywrightError:
        return set()
    return {match.group("node") for match in NODE_ROUTE_PATTERN.finditer(html)}


def _point_frame(page: Page, route: str) -> None:
    """
    Point the sportsbook frame at one coupon route.

    Parameters
    ----------
    page : Page
        Browser page that embeds the app.
    route : str
        Absolute sportsbook route, empty to leave the frame where it is.

    Note
    ----
    A sport page already points its frame at that sport's hub, so the hub is
    read without touching the frame and only a competition coupon needs the
    frame to be sent somewhere the parent page has no link for.
    """
    if not route:
        return
    payload = {
        "selector": SPORTSBOOK_FRAME_SELECTOR,
        "src": f"{SPORTSBOOK_DELEGATE_PATH}?path={route.lstrip('/')}",
    }
    page.evaluate(POINT_FRAME_SCRIPT, payload)


def _sport_pages(page: Page) -> list[tuple[str, str]]:
    """
    Read the sport pages the landing page links to.

    Parameters
    ----------
    page : Page
        Page holding the rendered site navigation.

    Returns
    -------
    list[tuple[str, str]]
        Pairs of provider sport slug and absolute page URL, in page order.

    Note
    ----
    In-play and results pages are left out, because neither publishes a
    pre-match result market of its own.
    """
    hrefs = page.locator("a").evaluate_all(
        "elements => elements.map(element => element.href).filter(Boolean)"
    )
    found: dict[str, str] = {}
    for href in hrefs:
        if not href.startswith(BASE_URL):
            continue
        match = SPORT_PAGE_PATTERN.match(href[len(BASE_URL):])
        if match is None or match.group("slug") in EXCLUDED_SPORT_SLUGS:
            continue
        found.setdefault(match.group("slug"), href)
    return list(found.items())


def _goto(page: Page, url: str, timeout_ms: int) -> bool:
    """
    Open one page and report whether it loaded.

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
    """
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    except PlaywrightError:
        return False
    return response is None or response.status < 400


def _frame_text(frame: Frame) -> str:
    """
    Read the rendered document of the sportsbook frame.

    Parameters
    ----------
    frame : Frame
        Sportsbook frame to read.

    Returns
    -------
    str
        The frame's HTML, or an empty string when it cannot be read.

    Note
    ----
    A frame that is still navigating, or one the host answered with an error
    document, raises instead of returning markup, and both are normal during a
    walk, so they are reported as an unreadable frame rather than raised.
    """
    try:
        return frame.content()
    except PlaywrightError:
        return ""


def _wrap_parts(catalogue: dict[str, str], parts: list[str]) -> str:
    """
    Combine marked coupons and the market catalogue into one capture document.

    Parameters
    ----------
    catalogue : dict[str, str]
        Market label per bet-type identifier, as the coupons declared them.
    parts : list[str]
        Marked coupon documents.

    Returns
    -------
    str
        HTML document holding the catalogue and every captured row.
    """
    header = (
        '<!doctype html><html lang="es"><head><meta charset="utf-8">'
        "<title>Luckia captured event rows</title></head><body>"
    )
    catalogue_tag = (
        f'<script type="application/json" {CATALOGUE_ATTRIBUTE}>'
        f"{json.dumps(catalogue, ensure_ascii=False)}</script>"
    )
    return "\n".join([header, catalogue_tag, *parts, "</body></html>"])


# What: JavaScript that points the sportsbook frame at one coupon route.
# Business rule: The app reads the coupon it must render from its own route,
# which the parent page cannot address, so the walk sets the frame's source
# through the operator's own delegate path.
# Format: JavaScript function source passed to a Playwright page evaluation.
POINT_FRAME_SCRIPT = """
({selector, src}) => {
    const frame = document.querySelector(selector);
    if (!frame) return false;
    frame.src = src;
    return true;
}
"""

# What: JavaScript that marks every market row of a rendered coupon.
# Business rule: Each captured row carries the sport, competition, and page it
# came from, so the parser never has to re-derive them from a page, and the
# coupon's own market catalogue and competition routes travel with it because
# the catalogue is what identifies a market.
# Format: JavaScript function source passed to a Playwright frame evaluation.
MARK_COUPON_SCRIPT = """
(meta) => {
    const element = (tag, className, text) => {
        const node = document.createElement(tag);
        node.className = className;
        node.textContent = text;
        return node;
    };
    const copyPicks = group => {
        const copy = document.createElement('div');
        copy.className = 'lp-event__picks-group';
        copy.setAttribute('data-bettypeid', group.getAttribute('data-bettypeid') || '');
        group.querySelectorAll('.lp-event__pick').forEach(pick => {
            const price = pick.querySelector('.lp-event__pick-content');
            const copyPick = element('div', 'lp-event__pick', '');
            copyPick.setAttribute('data-pick', pick.getAttribute('data-pick') || '');
            copyPick.appendChild(
                element('span', 'lp-event__pick-content', price ? price.textContent.trim() : '')
            );
            copy.appendChild(copyPick);
        });
        return copy;
    };
    const catalogue = {};
    document.querySelectorAll('.lp-event-filters__link[data-id]').forEach(link => {
        const label = link.textContent.trim();
        if (label) catalogue[link.getAttribute('data-id')] = label;
    });
    const routes = {};
    document.querySelectorAll('a[href*="/apuestas/"]').forEach(link => {
        const href = link.getAttribute('href');
        const found = href.match(
            /^\\/apuestas\\/([a-z0-9-]+)\\/[^"?]+\\/\\d+\\/\\?[^"]*feedProviderId=1/
        );
        if (!found) return;
        const slug = found[1];
        const route = href.replace('&amp;', '&');
        const label = (link.textContent || '').trim().replace(/\\s+/g, ' ');
        const known = routes[slug] || (routes[slug] = []);
        if (!known.some(item => item[0] === route)) known.push([route, label]);
    });
    const menu = [...document.querySelectorAll('a[class*="c-sport-navigation__item"]')]
        .map(link => link.getAttribute('href') || '');
    const rows = [];
    document.querySelectorAll('.lp-event.event-layout').forEach(row => {
        if (!row.querySelector('[data-bettypeid]')) return;
        const family = row.closest('.lp-event-family');
        const name = family ? family.querySelector('.lp-event-family__name strong') : null;
        const competition = name ? name.textContent.trim() : meta.competition;
        const wrapper = document.createElement('div');
        wrapper.setAttribute(meta.group, '');
        wrapper.setAttribute(meta.sportAttribute, meta.sport);
        wrapper.setAttribute(meta.sourceAttribute, meta.source);
        wrapper.setAttribute(meta.competitionAttribute, competition);
        const kickoff = row.querySelector('.lp-event__extra-date');
        if (kickoff) {
            wrapper.appendChild(element('span', 'lp-event__extra-date', kickoff.textContent.trim()));
        }
        row.querySelectorAll('.lp-event__team-name-text').forEach(team => {
            wrapper.appendChild(element('span', 'lp-event__team-name-text', team.textContent.trim()));
        });
        row.querySelectorAll('[data-bettypeid]').forEach(group => wrapper.appendChild(copyPicks(group)));
        rows.push(wrapper.outerHTML);
    });
    return {rows, catalogue, routes, menu};
}
"""

