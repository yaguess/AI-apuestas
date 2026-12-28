"""Read-only Playwright capture of Codere's public pre-match coupon.

Codere publishes its sportsbook as a client-side Ionic/Angular app that receives
prices over its own service endpoints, so the DOM is the only dependable source
and this capture stops at the raw HTML checkpoint. The app passes a sport and a
competition through router state rather than the URL, so every page beyond the
landing coupon is reached by driving the app's own rendered navigation and
waiting for the coupon to swap. Parsing and storage are a later step that reads
the file this module returns.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from ...common_functions.browser import IMAGE_FREE_ARGUMENTS
from ...common_functions.constants import DEFAULT_TIMEOUT_MS, USER_AGENT
from .errors import CodereError
from .parser import (
    COMPETITION_ATTRIBUTE,
    GROUP_ATTRIBUTE,
    SOURCE_ATTRIBUTE,
    SPORT_ATTRIBUTE,
)
from .storage import save_raw_html

# What: Codere sportsbook origin.
# Use case: Relative routes discovered in the page are resolved against it.
# Format: Absolute HTTPS origin without a trailing slash.
BASE_URL = "https://m.apuestas.codere.es"

# What: Path of the Spanish sportsbook client.
# Use case: The client is served from this path, and its hash routes hang off it.
# Format: Absolute path with a trailing slash.
SPORTSBOOK_PATH = "/deportesEs/"

# What: Codere public pre-match coupon page.
# Use case: Default navigation target for live captures; it renders the
# site-wide pre-match coupon the rest of the walk starts from.
# Format: Absolute HTTPS URL.
DEFAULT_URL = f"{BASE_URL}{SPORTSBOOK_PATH}#/HomePage"

# What: Browser build the capture launches.
# Business rule: Codere's edge refuses the bundled headless Chromium build with a
# 403 deny, while the Chrome build installed on the machine is served the same
# public coupon a visitor sees; the capture therefore asks for that channel.
# Format: Playwright channel name.
BROWSER_CHANNEL = "chrome"

# What: Locale and timezone asked of the captured browser.
# Business rule: Market names and kickoff labels must match the Spanish market
# the quotes describe.
# Format: Dict of Playwright browser-context options.
CAPTURE_CONTEXT_SETTINGS = {"locale": "es-ES", "timezone_id": "Europe/Madrid"}

# What: Viewport asked of the captured browser.
# Business rule: The coupon renders its competition rows only at a desktop width.
# Format: Dict with the pixel width and height of the page.
SPORTSBOOK_VIEWPORT = {"width": 1440, "height": 1400}

# What: Sidebar endpoint publishing the site's own sport and competition menu.
# Business rule: The client derives its labels, sport handles, and competition
# catalogue from this payload, so discovery reuses it instead of guessing slugs.
# Format: Same-origin absolute path returning JSON.
MENU_ENDPOINT = "/NavigationService/LeftMenu/GetMenuLeft"

# What: CSS selector for one rendered event row.
# Business rule: The row is the only event unit the landing coupon and the
# competition pages render alike, so it is what a capture marks and what the
# parser reads back.
# Format: CSS element-and-class selector.
ROW_SELECTOR = ".game-row"

# What: CSS selector for the highlighted-competition entries of the sidebar.
# Business rule: These entries open a competition's full coupon, which the
# landing page only previews.
# Format: CSS element selector for each entry.
SIDEBAR_SECTION_SELECTOR = "ion-list.menuLatSections ion-item"

# What: CSS selector for the sport entries of the sidebar.
# Business rule: These entries open a sport's country-and-competition index,
# which is where every competition of that sport is reachable from.
# Format: CSS element selector for each entry.
SPORT_ITEM_SELECTOR = "ion-list.menuLatEventos ion-item"

# What: CSS selector for one country of a sport's index page.
# Business rule: A country groups the competitions of one region and renders
# them only once it is expanded.
# Format: CSS element selector.
COUNTRY_SELECTOR = "sp-items-dropdown"

# What: CSS selector marking a country whose competitions are already rendered.
# Business rule: The accordion survives a return to the sport page, so an
# already open country must not be clicked again, which would close it.
# Format: CSS element-and-class selector.
COUNTRY_OPEN_SELECTOR = ".items-dropdown-container"

# What: CSS selector for one rendered competition entry.
# Business rule: Clicking a competition entry swaps the coupon to that
# competition's own list of events.
# Format: CSS element selector.
LEAGUE_ITEM_SELECTOR = "sp-items-dropdown sp-item"

# What: Sidebar sections that hold no pre-match sport coupon.
# Business rule: A live, fantasy, survivor, or today section either publishes no
# pre-match result market or repeats events the competition pages list in full,
# so only the highlighted competitions of the sidebar are walked.
# Format: Frozen set of exact, case-sensitive Spanish section labels.
EXCLUDED_SECTION_LABELS = frozenset(
    {"Hoy", "Ahora en directo", "Codere Fantasy", "Codere Survivor"}
)

# What: Label prefix Codere gives an outright competition.
# Business rule: An outright lists tournament markets rather than a head-to-head
# result, so it can never carry a 1X2 or moneyline quote and is not walked.
# Format: Lowercase Spanish label prefix as the client renders it.
OUTRIGHT_LABEL_PREFIX = "anticipadas"

# What: Route fragment of the client's outright page.
# Business rule: A competition without a head-to-head coupon lands here, and
# knowing it stops the walk from waiting out a settle budget on an empty page.
# Format: Lowercase route-name fragment as it appears in the page URL.
OUTRIGHTS_ROUTE_MARKER = "MercadosPage"

# What: Sport handle the landing coupon defaults to.
# Business rule: The landing coupon is the client's football hub, and the walk
# records this handle for any row that does not name its own sport.
# Format: Lowercase provider sport handle.
DEFAULT_SPORT_HANDLE = "soccer"

# What: Pattern of the sport handle in a coupon page URL.
# Business rule: A page asked for a specific sport names it in the route, which
# is a better fallback than the default handle.
# Format: Regular expression with the named group handle.
SPORT_HANDLE_PATTERN = re.compile(r"sportHandle=(?P<handle>[A-Za-z0-9_]+)")

# What: Pattern of the sport handle in a sport icon file name.
# Business rule: A sidebar entry also names its sport through its icon, which
# attributes rows of an entry the menu payload does not describe.
# Format: Regular expression with the named group handle.
SPORT_ICON_PATTERN = re.compile(r"icon-(?P<handle>[a-z0-9_-]+)-color\.svg")

# What: Button label that accepts the cookie notice.
# Business rule: The notice covers the coupon until it is accepted, and its
# confirm button is the only one that grants access to the page.
# Format: Exact Spanish button label.
CONSENT_ACCEPT_LABEL = "Aceptar"

# What: Timeout for clicking the consent button.
# Business rule: An absent or covered button must not stall the whole capture.
# Units: Milliseconds.
CONSENT_BUTTON_TIMEOUT_MS = 4_000

# What: Timeout for the landing coupon's rows to finish rendering.
# Business rule: The coupon is built after the document loads; a page that never
# renders a row is treated as empty rather than as a failure.
# Units: Milliseconds.
COUPON_RENDER_TIMEOUT_MS = 25_000

# What: Timeout for a driven sport page to render its countries.
# Business rule: A sport index is heavier than a competition coupon, so it gets
# the longer budget that a sport with no competition in season needs as well.
# Units: Milliseconds.
SPORT_SETTLE_TIMEOUT_MS = 8_000

# What: Timeout for a driven competition's coupon to render its rows.
# Business rule: A driven click swaps the coupon asynchronously, so each entry
# gets a bounded budget before the walk moves on instead of stalling the run.
# Units: Milliseconds.
ENTRY_SETTLE_TIMEOUT_MS = 5_000

# What: Interval between checks that the landing coupon has stopped growing.
# Business rule: Rows arrive in batches, so the count is polled until it stops
# growing rather than read once.
# Units: Milliseconds.
COUPON_POLL_MS = 1_500

# What: Interval between checks that a driven entry's coupon has loaded.
# Business rule: A driven click settles in a few hundred milliseconds, so this
# bounded poll keeps a walk over hundreds of entries affordable.
# Units: Milliseconds.
ENTRY_POLL_MS = 400

# What: Greatest number of competition entries one country contributes.
# Business rule: A country cannot plausibly publish more competitions than this,
# and the bound keeps a mis-rendered country from looping without end.
# Units: Count of entries.
MAX_LEAGUES_PER_COUNTRY = 60


class CodereScrapeError(CodereError):
    """A live capture failed or returned no trustworthy HTML."""


def scrape_codere(
    *,
    data_dir: Path,
    headless: bool = True,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str = DEFAULT_URL,
    all_sports: bool = True,
) -> tuple[Path, str]:
    """
    Capture the public Codere pre-match coupon and save the raw HTML.

    Parameters
    ----------
    data_dir : Path
        Root directory for raw captures.
    headless : bool
        Whether the browser runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        Codere coupon URL to open.
    all_sports : bool
        Whether to walk every discoverable sport and competition, instead of
        stopping at the landing coupon and its highlighted competitions.

    Returns
    -------
    tuple[Path, str]
        Saved raw HTML path and the landing coupon's URL.

    Raises
    ------
    CodereScrapeError
        If the live capture cannot produce trustworthy HTML.
    """
    captured_at = datetime.now(timezone.utc)
    html, final_url = _capture_html(
        headless=headless,
        timeout_ms=timeout_ms,
        url=url,
        all_sports=all_sports,
    )
    raw_path = save_raw_html(data_dir, html, captured_at)
    return raw_path, final_url


def _capture_html(
    *,
    headless: bool,
    timeout_ms: int,
    url: str,
    all_sports: bool,
) -> tuple[str, str]:
    """
    Render the public coupon in a fresh browser.

    Parameters
    ----------
    headless : bool
        Whether the browser runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        Codere coupon URL to open.
    all_sports : bool
        Whether to walk every discoverable sport and competition.

    Returns
    -------
    tuple[str, str]
        Combined rendered HTML marking every captured row and the landing
        coupon's URL.

    Raises
    ------
    CodereScrapeError
        If the coupon cannot be opened or renders no event row.
    """
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=headless, channel=BROWSER_CHANNEL, args=IMAGE_FREE_ARGUMENTS
        )
        try:
            context = browser.new_context(
                user_agent=USER_AGENT,
                viewport=SPORTSBOOK_VIEWPORT,
                **CAPTURE_CONTEXT_SETTINGS,
            )
            return _capture_walk(context, url, timeout_ms, all_sports)
        finally:
            browser.close()


def _capture_walk(
    context: BrowserContext,
    url: str,
    timeout_ms: int,
    all_sports: bool,
) -> tuple[str, str]:
    """
    Drive the app through its navigation and capture every coupon it renders.

    Parameters
    ----------
    context : BrowserContext
        Browser context the coupon pages are created in.
    url : str
        Codere coupon URL to open.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    all_sports : bool
        Whether to walk every discoverable sport and competition.

    Returns
    -------
    tuple[str, str]
        Combined marked HTML and the landing coupon's URL.

    Raises
    ------
    CodereScrapeError
        If the landing coupon does not load or renders no event row.
    """
    page = context.new_page()
    page.set_default_timeout(timeout_ms)
    try:
        if not _goto(page, url, timeout_ms):
            raise CodereScrapeError(f"Codere coupon page did not load: {url}")
        _accept_consent(page)
        if _await_rows(page, timeout_ms) == 0:
            raise CodereScrapeError(f"No event rows were rendered on {page.url}")
        return _wrap_rows(_walk_surfaces(page, timeout_ms, all_sports)), url
    finally:
        page.close()


def _walk_surfaces(page: Page, timeout_ms: int, all_sports: bool) -> list[str]:
    """
    Drive the app through every coupon surface and collect its marked rows.

    Parameters
    ----------
    page : Page
        Browser page the walk drives and reads.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    all_sports : bool
        Whether to walk every discoverable sport and competition.

    Returns
    -------
    list[str]
        One marked wrapper per captured row, in visit order.
    """
    walk = NavigationWalk(page, timeout_ms, _read_menu(page))
    walk.capture_landing_coupon()
    walk.capture_highlighted_competitions()
    if all_sports:
        walk.capture_sport_indexes()
    return walk.parts


class NavigationWalk:
    """
    Drive the coupon app page by page and collect one marked group per row.

    Parameters
    ----------
    page : Page
        Browser page the walk drives and reads.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    sport_by_label : dict[str, str]
        Sport handle per navigation label, read from the site's own menu.

    Note
    ----
    The app passes a sport and a competition through router state, so a plain
    URL load cannot reach them; every page is therefore reached by clicking the
    navigation the app rendered and read as the DOM it produced.
    """

    def __init__(self, page: Page, timeout_ms: int, sport_by_label: dict[str, str]) -> None:
        self._page = page
        self._timeout_ms = timeout_ms
        self._sport_by_label = sport_by_label
        self._parts: list[str] = []

    @property
    def parts(self) -> list[str]:
        """
        Read the marked groups this walk captured.

        Returns
        -------
        list[str]
            One marked wrapper per captured row, in visit order.
        """
        return self._parts

    def capture_landing_coupon(self) -> None:
        """
        Capture the rows of the landing coupon the walk starts on.
        """
        self._capture_current(_page_sport(self._page), "")

    def capture_highlighted_competitions(self) -> None:
        """
        Open every highlighted competition of the sidebar and capture it.

        Note
        ----
        The landing coupon previews a few events per competition while a
        competition's own page lists all of them, so both are captured and the
        parser deduplicates the events they share.
        """
        for entry in self._sidebar_entries(SIDEBAR_SECTION_SELECTOR):
            if not self._skip_entry(entry):
                self.capture_entry(entry, SIDEBAR_SECTION_SELECTOR)

    def capture_sport_indexes(self) -> None:
        """
        Open every sport, then every competition of that sport, and capture it.

        Note
        ----
        A sport page is an index of countries and renders no coupon row of its
        own; a country expands to its competitions and each competition opens
        its own coupon, which is the widest pre-match surface the public site
        exposes.
        """
        for entry in self._sidebar_entries(SPORT_ITEM_SELECTOR):
            self.capture_entry(entry, SPORT_ITEM_SELECTOR)
            self.capture_countries(entry)

    def capture_countries(self, sport: tuple[str, str, str]) -> None:
        """
        Walk every country of the sport page the walk currently shows.

        Parameters
        ----------
        sport : tuple[str, str, str]
            Label, markup, and sport handle of the sport being walked.

        Note
        ----
        The country count is read once the index has rendered, which is what the
        loop iterates; each country's competitions are reached by returning to
        the sport page, because opening one competition leaves it.
        """
        countries = _await_count(self._page, COUNTRY_SELECTOR, SPORT_SETTLE_TIMEOUT_MS)
        for index in range(countries):
            self._capture_country(sport, index)

    def capture_entry(self, entry: tuple[str, str, str], selector: str) -> bool:
        """
        Click one navigation entry, wait for its coupon, and capture its rows.

        Parameters
        ----------
        entry : tuple[str, str, str]
            Label, markup, and sport handle of the entry to open.
        selector : str
            CSS selector matching each entry of the navigation to click in.

        Returns
        -------
        bool
            True when the entry was clicked, which is what lets its own page be
            walked further.

        Note
        ----
        An entry whose page renders no row is still consumed and still reports a
        successful click: what the parser judges is the page markup, not this
        walk, and a sport index renders no row of its own.
        """
        if not _click_entry(self._page, entry[0], selector):
            return False
        _await_entry_rows(self._page, self._timeout_ms)
        self._capture_current(entry[2], "")
        return True

    def _skip_entry(self, entry: tuple[str, str, str]) -> bool:
        """
        Tell whether one sidebar entry holds no pre-match sport coupon.

        Parameters
        ----------
        entry : tuple[str, str, str]
            Label, markup, and sport handle of the entry.

        Returns
        -------
        bool
            True when the entry is excluded by label or is an outright.
        """
        return entry[0] in EXCLUDED_SECTION_LABELS or _is_outright(entry[0])

    def _capture_country(self, sport: tuple[str, str, str], index: int) -> None:
        """
        Capture every competition of one country of the sport page.

        Parameters
        ----------
        sport : tuple[str, str, str]
            Label, markup, and sport handle of the sport being walked.
        index : int
            Position of the country on the sport page.

        Note
        ----
        Opening a competition leaves the sport page, so every competition is
        reached by returning to the page and expanding its country again; the
        competitions are addressed by their rendered label because the index the
        page assigned them is only valid for one render.
        """
        if not self._show_country(sport, index):
            return
        labels = self._country_leagues(index)
        for label in labels[:MAX_LEAGUES_PER_COUNTRY]:
            self._capture_league(sport, index, label)

    def _capture_league(
        self,
        sport: tuple[str, str, str],
        index: int,
        label: str,
    ) -> None:
        """
        Open one competition of a country and capture the coupon it renders.

        Parameters
        ----------
        sport : tuple[str, str, str]
            Label, markup, and sport handle of the sport being walked.
        index : int
            Position of the country on the sport page.
        label : str
            Rendered label of the competition to open.
        """
        if not self._show_country(sport, index):
            return
        if not _click_country_league(self._page, index, label):
            return
        _await_entry_rows(self._page, self._timeout_ms)
        self._capture_current(sport[2], label)

    def _show_country(self, sport: tuple[str, str, str], index: int) -> bool:
        """
        Return to the sport page and expand one country of it.

        Parameters
        ----------
        sport : tuple[str, str, str]
            Label, markup, and sport handle of the sport being walked.
        index : int
            Position of the country to expand.

        Returns
        -------
        bool
            True when the country is shown with its competitions rendered.

        Note
        ----
        Opening a competition leaves the sport page, so the page is returned to
        it first; the client restores its own history entry with the country
        already expanded, and pressing the sport entry again is the fallback for
        a page that lost its state.
        """
        if not self._on_sport_page():
            return self._reopen_sport(sport, index)
        if not _expand_country(self._page, index):
            return False
        return _await_count(self._page, LEAGUE_ITEM_SELECTOR, ENTRY_SETTLE_TIMEOUT_MS) > 0

    def _on_sport_page(self) -> bool:
        """
        Tell whether the page currently shows a sport's country index.

        Returns
        -------
        bool
            True when the sport index is rendered, False when a competition is.
        """
        if _count(self._page, COUNTRY_SELECTOR) > 0:
            return True
        self._page.go_back()
        return _await_count(self._page, COUNTRY_SELECTOR, SPORT_SETTLE_TIMEOUT_MS) > 0

    def _reopen_sport(self, sport: tuple[str, str, str], index: int) -> bool:
        """
        Press the sport's sidebar entry again and expand one of its countries.

        Parameters
        ----------
        sport : tuple[str, str, str]
            Label, markup, and sport handle of the sport being walked.
        index : int
            Position of the country to expand.

        Returns
        -------
        bool
            True when the country is shown with its competitions rendered.

        Note
        ----
        The sport index is normally restored by going back; this path covers a
        history entry the client dropped, and it is the only case where the walk
        re-presses the navigation.
        """
        if not _click_entry(self._page, sport[0], SPORT_ITEM_SELECTOR):
            return False
        _await_count(self._page, COUNTRY_SELECTOR, SPORT_SETTLE_TIMEOUT_MS)
        if not _expand_country(self._page, index):
            return False
        return _await_count(self._page, LEAGUE_ITEM_SELECTOR, ENTRY_SETTLE_TIMEOUT_MS) > 0

    def _country_leagues(self, index: int) -> list[str]:
        """
        Read the competition labels one expanded country renders.

        Parameters
        ----------
        index : int
            Position of the country on the sport page.

        Returns
        -------
        list[str]
            Unique competition labels in render order.

        Note
        ----
        Labels are read from the country itself, so a competition can never be
        opened through another country's entry.
        """
        _await_count(self._page, LEAGUE_ITEM_SELECTOR, ENTRY_SETTLE_TIMEOUT_MS)
        labels = self._page.evaluate(READ_COUNTRY_LEAGUES_SCRIPT, index) or []
        return list(dict.fromkeys(label for label in labels if label and not _is_outright(label)))

    def _capture_current(self, sport: str, competition: str) -> bool:
        """
        Mark and store every row of the coupon the page currently renders.

        Parameters
        ----------
        sport : str
            Sport handle the rows belong to when they name none themselves.
        competition : str
            Competition label to record, empty when the rows name their own.

        Returns
        -------
        bool
            True when the page rendered at least one row.
        """
        meta = _mark_meta(self._page, sport, competition)
        marked = self._page.locator(ROW_SELECTOR).evaluate_all(MARK_ROWS_SCRIPT, meta)
        rows = list(marked)
        self._parts.extend(rows)
        return bool(rows)

    def _sidebar_entries(self, selector: str) -> list[tuple[str, str, str]]:
        """
        Read the navigation entries one selector matches from the rendered page.

        Parameters
        ----------
        selector : str
            CSS selector matching each entry.

        Returns
        -------
        list[tuple[str, str, str]]
            Label, markup, and sport handle of each entry, in render order.
        """
        found = self._page.evaluate(READ_ENTRIES_SCRIPT, selector)
        return [_entry(item, self._sport_by_label) for item in found]


def _entry(found: dict[str, str], sport_by_label: dict[str, str]) -> tuple[str, str, str]:
    """
    Resolve one rendered navigation entry into clickable capture metadata.

    Parameters
    ----------
    found : dict[str, str]
        Rendered label and markup of the entry.
    sport_by_label : dict[str, str]
        Sport handle per navigation label, read from the site's own menu.

    Returns
    -------
    tuple[str, str, str]
        Label, markup, and sport handle of the entry.

    Note
    ----
    The menu payload is the site's own statement of which sport an entry
    belongs to; an entry it does not describe falls back to the sport its icon
    file names.
    """
    label = found["label"]
    handle = sport_by_label.get(label) or _icon_handle(found["markup"])
    return label, found["markup"], handle or DEFAULT_SPORT_HANDLE


def _is_outright(label: str) -> bool:
    """
    Tell whether one competition label names an outright.

    Parameters
    ----------
    label : str
        Competition label as the client renders it.

    Returns
    -------
    bool
        True when the label starts with Codere's outright prefix.
    """
    return label.strip().lower().startswith(OUTRIGHT_LABEL_PREFIX)


def _read_menu(page: Page) -> dict[str, str]:
    """
    Read the sport handle of every navigation label from the site's own menu.

    Parameters
    ----------
    page : Page
        Browser page holding the menu endpoint.

    Returns
    -------
    dict[str, str]
        Sport handle per label, covering sports and highlighted competitions.

    Note
    ----
    The payload is requested from the page's own origin, so the capture keeps
    using the client's navigation as its source of truth instead of hard-coding
    a sport list that would drift.
    """
    try:
        return dict(page.evaluate(READ_MENU_SCRIPT, MENU_ENDPOINT))
    except (PlaywrightTimeoutError, ValueError):
        return {}


def _await_rows(page: Page, timeout_ms: int) -> int:
    """
    Wait until the landing coupon's event rows stop arriving.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.
    timeout_ms : int
        Navigation budget, used only when it is tighter than the render budget.

    Returns
    -------
    int
        Number of rows present once rendering settled, zero when the coupon
        rendered none.

    Note
    ----
    The app builds the coupon after the document loads and adds rows in batches,
    so a fixed sleep either reads a half-built coupon or wastes time on a page
    with no events.
    """
    return _await_count(page, ROW_SELECTOR, min(timeout_ms, COUPON_RENDER_TIMEOUT_MS), COUPON_POLL_MS)


def _await_entry_rows(page: Page, timeout_ms: int) -> int:
    """
    Wait until a driven competition has rendered its rows.

    Parameters
    ----------
    page : Page
        Browser page holding the coupon.
    timeout_ms : int
        Navigation budget, used only when it is tighter than the settle budget.

    Returns
    -------
    int
        Number of rows rendered, zero when the coupon holds none.

    Note
    ----
    A competition without a head-to-head coupon lands on the outright route,
    which is known to hold no result row, so it is not worth waiting out.
    """
    if OUTRIGHTS_ROUTE_MARKER in page.url:
        return 0
    return _await_count(page, ROW_SELECTOR, min(timeout_ms, ENTRY_SETTLE_TIMEOUT_MS), ENTRY_POLL_MS)


def _await_count(
    page: Page,
    selector: str,
    budget_ms: int,
    poll_ms: int = ENTRY_POLL_MS,
) -> int:
    """
    Poll a selector until its match count stops growing.

    Parameters
    ----------
    page : Page
        Browser page to measure.
    selector : str
        CSS selector whose matches are counted.
    budget_ms : int
        Greatest time to keep polling.
    poll_ms : int
        Interval between two measurements.

    Returns
    -------
    int
        Match count once it is stable, or the last count when the budget ran
        out.

    Note
    ----
    The app renders asynchronously and in batches, so a page either settles on a
    count or genuinely holds none; only the count distinguishes the two, and a
    page that renders nothing is not an error.
    """
    elapsed = 0
    previous = 0
    while elapsed < budget_ms:
        count = _count(page, selector)
        if count > 0 and count == previous:
            return count
        previous = count
        page.wait_for_timeout(poll_ms)
        elapsed += poll_ms
    return previous


def _page_sport(page: Page) -> str:
    """
    Read the sport handle the landing coupon page was asked for.

    Parameters
    ----------
    page : Page
        Browser page showing the landing coupon.

    Returns
    -------
    str
        Sport handle named by the page route, else the landing default.

    Note
    ----
    The landing coupon keeps its sport out of the rendered DOM, so the route is
    the only place the handle of that page can be read from.
    """
    match = SPORT_HANDLE_PATTERN.search(page.url)
    return match.group("handle") if match else DEFAULT_SPORT_HANDLE


def _icon_handle(markup: str) -> str:
    """
    Read the sport handle an entry's markup names through its icon.

    Parameters
    ----------
    markup : str
        Rendered markup of one navigation entry.

    Returns
    -------
    str
        Sport handle from the entry's icon, else an empty string.
    """
    match = SPORT_ICON_PATTERN.search(markup)
    return match.group("handle") if match else ""


def _mark_meta(page: Page, sport: str, competition: str) -> dict[str, str]:
    """
    Build the capture metadata one page's rows are marked with.

    Parameters
    ----------
    page : Page
        Browser page holding the rows.
    sport : str
        Sport handle the rows belong to.
    competition : str
        Competition label to record, empty when the rows name their own.

    Returns
    -------
    dict[str, str]
        Marker attribute names plus the sport, URL, and competition to record.
    """
    return {
        "sport": sport,
        "source": page.url,
        "competition": competition,
        "group": GROUP_ATTRIBUTE,
        "sportAttribute": SPORT_ATTRIBUTE,
        "sourceAttribute": SOURCE_ATTRIBUTE,
        "competitionAttribute": COMPETITION_ATTRIBUTE,
    }


def _click_entry(page: Page, label: str, selector: str) -> bool:
    """
    Click the navigation entry carrying one label.

    Parameters
    ----------
    page : Page
        Browser page holding the navigation.
    label : str
        Entry label to click.
    selector : str
        CSS selector matching each entry.

    Returns
    -------
    bool
        True when an entry carrying the label was found and clicked.

    Note
    ----
    The app binds its routing to a pressable child of the entry, so the click is
    dispatched on that child; a missing entry is reported instead of raised,
    because the navigation changes as the walk moves through pages.
    """
    return bool(page.evaluate(CLICK_ENTRY_SCRIPT, {"selector": selector, "label": label}))


def _click_country_league(page: Page, index: int, label: str) -> bool:
    """
    Click one competition entry inside a country the page has expanded.

    Parameters
    ----------
    page : Page
        Browser page showing the expanded country.
    index : int
        Position of the country on the sport page.
    label : str
        Rendered label of the competition to open.

    Returns
    -------
    bool
        True when the country holds that competition and it was clicked.

    Note
    ----
    The competition is addressed by its label inside its own country, so a
    country that renders after the one being walked can never capture the click.
    """
    return bool(page.evaluate(CLICK_COUNTRY_LEAGUE_SCRIPT, {"index": index, "label": label}))


def _expand_country(page: Page, index: int) -> bool:
    """
    Expand one country of the sport page so it renders its competitions.

    Parameters
    ----------
    page : Page
        Browser page showing the sport index.
    index : int
        Position of the country to expand.

    Returns
    -------
    bool
        True when the country exists and its competitions are rendered.

    Note
    ----
    The accordion keeps its state while the walk visits a competition, so an
    already expanded country is left alone; a collapsed one is opened with a
    real pointer click, because its header binds the toggle to a pointer
    gesture that a synthesized click does not trigger.
    """
    state = page.evaluate(READ_COUNTRY_SCRIPT, index)
    if state == "missing":
        return False
    if state == "open":
        return True
    page.mouse.click(*state)
    return True


def _count(page: Page, selector: str) -> int:
    """
    Count the elements one selector matches on the open page.

    Parameters
    ----------
    page : Page
        Browser page to measure.
    selector : str
        CSS selector to match.

    Returns
    -------
    int
        Number of matches.
    """
    return page.locator(selector).count()


def _goto(page: Page, url: str, timeout_ms: int) -> bool:
    """
    Open the landing coupon and report whether it loaded.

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
    The landing coupon is the only page reached by URL; every later page is
    reached by driving the app's own navigation.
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

    Note
    ----
    The notice is a client-side dialog, so it is clicked at most once and a
    missing or unhittable button is ignored: the coupon renders either way.
    """
    button = page.get_by_role("button", name=CONSENT_ACCEPT_LABEL, exact=False)
    if not button.count():
        return
    try:
        button.first.click(timeout=CONSENT_BUTTON_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        return


def _wrap_rows(parts: list[str]) -> str:
    """
    Combine marked event rows into one capture document.

    Parameters
    ----------
    parts : list[str]
        Marked row wrappers.

    Returns
    -------
    str
        HTML document holding every captured row.
    """
    return (
        '<!doctype html><html lang="es"><head><meta charset="utf-8">'
        "<title>Codere captured event rows</title></head><body>"
        + "\n".join(parts)
        + "</body></html>"
    )


# What: JavaScript that reads the sport handle of every navigation label.
# Business rule: The client's own menu names each sport and each highlighted
# competition, so discovery never relies on a hard-coded sport list.
# Format: JavaScript async function source passed to a Playwright page evaluation.
READ_MENU_SCRIPT = """
async (endpoint) => {
    const response = await fetch(endpoint, {headers: {'Accept': 'application/json'}});
    const payload = await response.json();
    const pairs = [];
    for (const sport of payload.sports || []) pairs.push([sport.Name, sport.SportHandle]);
    for (const league of payload.highlightsConfig || []) pairs.push([league.LeagueName, league.SportHandle]);
    return pairs;
}
"""

# What: JavaScript that reads the navigation entries one selector matches.
# Business rule: Each entry is clicked by its rendered label, and its own markup
# is kept so the sport can be read from the icon when the menu omits the entry.
# Format: JavaScript function source passed to a Playwright page evaluation.
READ_ENTRIES_SCRIPT = """
(selector) => [...document.querySelectorAll(selector)]
    .map(node => ({
        label: node.textContent.trim(),
        markup: node.outerHTML,
    }))
    .filter(entry => entry.label)
"""

# What: JavaScript that clicks the navigation entry carrying one label.
# Business rule: The app routes from a pressable child of the entry, so the
# click is dispatched on that child rather than on the entry itself.
# Format: JavaScript function source passed to a Playwright page evaluation.
CLICK_ENTRY_SCRIPT = """
({selector, label}) => {
    const node = [...document.querySelectorAll(selector)]
        .find(candidate => candidate.textContent.trim() === label);
    if (!node) return false;
    const target = node.querySelector('button') || node.querySelector('span.ion-label') || node;
    target.click();
    return true;
}
"""

# What: JavaScript that reports how one country of a sport page is laid out.
# Business rule: A country renders its competitions only while expanded, and its
# header binds the toggle to a pointer gesture, so the header's position is what
# a real pointer click needs.
# Format: JavaScript function source passed to a Playwright page evaluation.
READ_COUNTRY_SCRIPT = """
(index) => {
    const dropdown = document.querySelectorAll('sp-items-dropdown')[index];
    if (!dropdown) return 'missing';
    if (dropdown.querySelector('.items-dropdown-container')) return 'open';
    const header = dropdown.querySelector('sp-accordion-header');
    if (!header) return 'missing';
    header.scrollIntoView({block: 'center'});
    const rect = header.getBoundingClientRect();
    return [rect.x + rect.width / 2, rect.y + rect.height / 2];
}
"""

# What: JavaScript that reads the competition labels one country renders.
# Business rule: The country's own entries are what its walk opens, so no
# competition can be reached through another country's entry.
# Format: JavaScript function source passed to a Playwright page evaluation.
READ_COUNTRY_LEAGUES_SCRIPT = """
(index) => {
    const dropdown = document.querySelectorAll('sp-items-dropdown')[index];
    if (!dropdown) return [];
    return [...dropdown.querySelectorAll('sp-item')].map(item => item.textContent.trim());
}
"""

# What: JavaScript that clicks one competition entry inside its own country.
# Business rule: The country is addressed by position and the competition by
# label, so a competition is only ever opened from the country that lists it.
# Format: JavaScript function source passed to a Playwright page evaluation.
CLICK_COUNTRY_LEAGUE_SCRIPT = """
({index, label}) => {
    const dropdown = document.querySelectorAll('sp-items-dropdown')[index];
    if (!dropdown) return false;
    const item = [...dropdown.querySelectorAll('sp-item')]
        .find(candidate => candidate.textContent.trim() === label);
    if (!item) return false;
    (item.querySelector('button, a') || item).click();
    return true;
}
"""

# What: JavaScript that clones each rendered event row into a marked wrapper.
# Business rule: Every captured row carries the sport, URL, and competition it
# came from, so the parser never has to re-derive them from a page.
# Format: JavaScript function source passed to a Playwright element evaluation.
MARK_ROWS_SCRIPT = """
(nodes, meta) => nodes.map(node => {
    const wrapper = document.createElement('div');
    const league = node.querySelector('p.most-wanted-league');
    wrapper.setAttribute(meta.group, '');
    wrapper.setAttribute(meta.sportAttribute, meta.sport);
    wrapper.setAttribute(meta.sourceAttribute, meta.source);
    wrapper.setAttribute(
        meta.competitionAttribute,
        meta.competition || (league ? league.textContent.trim() : '')
    );
    wrapper.appendChild(node.cloneNode(true));
    return wrapper.outerHTML;
})
"""
