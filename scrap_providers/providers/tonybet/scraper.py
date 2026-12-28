"""Read-only Playwright capture of TonyBet's public pre-match coupons.

TonyBet serves its sportsbook as a single-page application that fetches every
price from its platform host as JSON. A coupon requests only the sport it
displays, so the capture reproduces the app's own navigation: it opens the
football coupon, learns from the app's own line menu which sports currently
offer events, and opens each of those coupons while recording the documents the
app itself asks for rather than composing requests of its own.

Capturing stops at the JSON checkpoint: the documents of every coupon, together
with the sport configuration that declares each sport's result market, are
written verbatim, and parsing plus storage are a later step that reads the file
this module returns.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from playwright.sync_api import BrowserContext, Page
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from ...common_functions.browser import IMAGE_FREE_ARGUMENTS
from ...common_functions.constants import DEFAULT_TIMEOUT_MS, USER_AGENT
from .errors import TonybetError
from .storage import save_raw_json

# What: TonyBet public pre-match football coupon.
# Use case: Default navigation target for live captures; the sport routes of the
# walk are derived from the coupon URL it points at.
# Format: Absolute HTTPS URL.
DEFAULT_URL = "https://tonybet.es/es/prematch/football"

# What: Path of the platform endpoint serving the events and markets of a sport.
# Business rule: Only this endpoint publishes the priced event documents the
# parser reads, so no other traffic is retained.
# Format: Absolute path fragment.
EVENT_LIST_PATH = "/api/event/list"

# What: Path of the platform endpoint declaring the markets of each sport.
# Business rule: The configuration is what tells the parser which market of a
# sport is its full-match result, so the capture has to keep it.
# Format: Absolute path fragment.
SPORT_CONFIG_PATH = "/api/v4/sport/config"

# What: Path of the platform endpoint listing the sports of the pre-match line.
# Business rule: The walk only visits sports the provider itself announces, and
# the app requests this list on every coupon, so no route is guessed.
# Format: Absolute path fragment.
LINE_MENU_PATH = "/api/v4/menu/line"

# What: Settling time after a coupon's event list arrives.
# Business rule: A coupon keeps streaming updates after its list; one short wait
# lets them settle before the page is left.
# Units: Milliseconds.
COUPON_SETTLE_MS = 2_000

# What: Maximum wait for a coupon to request its own event list.
# Business rule: The app asks for the list right after the coupon renders, and
# waiting the whole navigation budget for a coupon that offers nothing would
# cost minutes across the sport walk.
# Units: Milliseconds.
EVENT_LIST_TIMEOUT_MS = 20_000

# What: Locale and timezone asked of the captured browser.
# Business rule: Coupon labels and kickoff rendering must match the Spanish
# market the quotes describe.
# Format: Dict of Playwright browser-context options.
COUPON_CONTEXT_SETTINGS = {"locale": "es-ES", "timezone_id": "Europe/Madrid"}

# What: Viewport asked of the captured browser.
# Business rule: The coupon renders its navigation only at a desktop width.
# Format: Dict with the pixel width and height of the page.
COUPON_VIEWPORT_SIZE = {"width": 1440, "height": 1400}

# What: Key of a capture holding the sport documents the walk collected.
# Business rule: Each entry records the coupon alias it came from, which is what
# maps a document to its normalized sport.
# Format: Lowercase object key.
SPORTS_SECTION = "sports"

# What: Key of a capture holding the provider's declared sport configuration.
# Business rule: The parser reads each sport's full-match result market from it.
# Format: Lowercase camel-case object key.
SPORT_CONFIG_SECTION = "sportConfig"

# What: Field and key holding a provider sport alias.
# Business rule: A coupon URL ends with this alias, and a sport document records
# it so the document stays attributable to its sport.
# Format: Lowercase object key.
ALIAS_FIELD = "alias"

# What: Key holding the events of a coupon document.
# Business rule: Every event documents exactly one fixture, and their provider
# sport id decides which result market applies.
# Format: Lowercase object key.
ITEMS_KEY = "items"

# What: Key holding the objects a coupon document references.
# Business rule: Participant, competition, and odds data live here, keyed by the
# event they belong to.
# Format: Lowercase object key.
RELATIONS_KEY = "relations"

# What: Holder key of the sport configuration payload.
# Business rule: The landing coupon's responses are split into the parts the
# capture keeps.
# Format: Lowercase object key.
CONFIG_PAYLOAD_KEY = "config"

# What: Holder key of the line menu payload.
# Business rule: The announced sports decide which coupons the walk visits.
# Format: Lowercase object key.
LINE_MENU_PAYLOAD_KEY = "lineMenu"

# What: Holder key of the priced event payload.
# Business rule: Exactly one such payload per coupon describes the sport of that
# coupon.
# Format: Lowercase object key.
EVENT_PAYLOAD_KEY = "events"

# What: Line menu field holding the sports the provider currently offers.
# Business rule: This list is the only source of coupon aliases the walk uses.
# Format: Lowercase object key.
LINE_SPORTS_FIELD = "sports"

# What: Line menu fields naming the sport and how many events it offers.
# Business rule: A menu entry is walked only when it is a real sport alias
# carrying events, which skips the provider's curated cross-sport selections.
# Format: Lowercase camel-case object keys.
SPORT_ALIAS_FIELD = "alias"
SPORT_EVENT_COUNT_FIELD = "countEvents"
SPORT_CUSTOM_FIELD = "isCustom"


class TonybetScrapeError(TonybetError):
    """A live capture failed or returned no trustworthy payload."""


class _CouponCapture:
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
        self.sport_config: dict[str, Any] | None = None
        self.line_menu: dict[str, Any] | None = None

    def walk(self) -> None:
        """
        Capture the landing coupon and every sport coupon it announces.

        Raises
        ------
        TonybetScrapeError
            If the landing coupon cannot be opened or publishes no sport
            configuration.
        """
        self._capture_landing()
        landing_alias = _route_alias(self.url)
        for alias in self._aliases():
            if alias != landing_alias:
                self._capture_sport(alias)

    def payload(self) -> str:
        """
        Render the captured documents as the JSON text to store.

        Returns
        -------
        str
            JSON capture holding the sport documents and sport configuration.

        Raises
        ------
        TonybetScrapeError
            If no coupon returned a priced event document.
        """
        if not self.sports:
            raise TonybetScrapeError("No sport coupon returned a pre-match payload")
        document = {
            SPORTS_SECTION: self.sports,
            SPORT_CONFIG_SECTION: self.sport_config,
        }
        return json.dumps(document, ensure_ascii=False)

    def _capture_landing(self) -> None:
        """
        Capture the landing coupon and the payloads it requests.

        Raises
        ------
        TonybetScrapeError
            If the landing coupon cannot be opened or publishes no sport
            configuration.
        """
        holder = self._payloads(self.url, _record_landing)
        config = _decode_document(holder.get(CONFIG_PAYLOAD_KEY))
        if config is None:
            raise TonybetScrapeError(
                f"The TonyBet coupon {self.url} published no sport configuration"
            )
        self.sport_config = config
        self.line_menu = _decode_document(holder.get(LINE_MENU_PAYLOAD_KEY))
        self._add_sport(holder.get(EVENT_PAYLOAD_KEY), _route_alias(self.url))

    def _capture_sport(self, alias: str) -> None:
        """
        Capture one sport coupon and keep its priced event document.

        Parameters
        ----------
        alias : str
            Provider sport alias of the coupon to open.

        Note
        ----
        A coupon that cannot be opened or offers no events is skipped, so the
        remaining sports are still captured.
        """
        url = _sport_coupon_url(self.url, alias)
        holder = self._payloads(url, _record_events)
        self._add_sport(holder.get(EVENT_PAYLOAD_KEY), alias)

    def _payloads(
        self,
        url: str,
        record: Callable[[dict[str, Any]], Callable[[Any], None]],
    ) -> dict[str, Any]:
        """
        Open one coupon and collect the payloads the app requests for it.

        Parameters
        ----------
        url : str
            Coupon URL to open.
        record : Callable[[dict[str, Any]], Callable[[Any], None]]
            Factory building the response listener for that coupon.

        Returns
        -------
        dict[str, Any]
            Captured payload texts by holder key, empty when the coupon cannot
            be opened or requests nothing before the wait runs out.
        """
        holder: dict[str, Any] = {}
        listener = record(holder)
        self.page.on("response", listener)
        try:
            self._open(url)
            self.page.wait_for_timeout(COUPON_SETTLE_MS)
        except PlaywrightError:
            return {}
        finally:
            self.page.remove_listener("response", listener)
        return holder

    def _open(self, url: str) -> None:
        """
        Open a coupon and wait for the app to request its own event list.

        Parameters
        ----------
        url : str
            Coupon URL to open.

        Raises
        ------
        PlaywrightError
            If the coupon cannot be opened or requests no event list in time.
        """
        wait_ms = min(self.timeout_ms, EVENT_LIST_TIMEOUT_MS)
        with self.page.expect_response(_is_event_list, timeout=wait_ms):
            self.page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=self.timeout_ms,
            )

    def _add_sport(self, body: Any, alias: str) -> None:
        """
        Record the event document of one coupon when it holds events.

        Parameters
        ----------
        body : Any
            Captured response text of the coupon, if any.
        alias : str
            Provider sport alias the document came from.
        """
        document = _sport_document(body, alias)
        if document is not None:
            self.sports.append(document)

    def _aliases(self) -> list[str]:
        """
        Read the sport aliases the provider's own line menu announces.

        Returns
        -------
        list[str]
            Aliases of the sports that currently offer events, in menu order.
        """
        entries = (self.line_menu or {}).get(LINE_SPORTS_FIELD) or []
        aliases = (_menu_alias(entry) for entry in entries)
        return [alias for alias in aliases if alias]


def scrape_tonybet(
    *,
    data_dir: Path,
    headless: bool = True,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str = DEFAULT_URL,
) -> tuple[Path, str]:
    """
    Capture public TonyBet sport coupons and save the raw payload.

    Parameters
    ----------
    data_dir : Path
        Root directory for raw captures.
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        TonyBet coupon URL to discover the sport navigation from.

    Returns
    -------
    tuple[Path, str]
        Saved raw payload path and the URL the capture started from.

    Raises
    ------
    TonybetScrapeError
        If the coupon cannot be opened or no sport yields a usable payload.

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
    Render every public sport coupon and merge the payloads they request.

    Parameters
    ----------
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        TonyBet coupon URL to discover the sport navigation from.

    Returns
    -------
    str
        JSON capture holding each sport's event documents and the provider's
        declared sport configuration.

    Raises
    ------
    TonybetScrapeError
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
            return _capture_sports(context, url, timeout_ms)
        finally:
            browser.close()


def _capture_sports(context: BrowserContext, url: str, timeout_ms: int) -> str:
    """
    Walk every discoverable sport coupon and render the captured documents.

    Parameters
    ----------
    context : BrowserContext
        Browser context the capture page is created in.
    url : str
        TonyBet coupon URL to discover the sport navigation from.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.

    Returns
    -------
    str
        JSON capture holding each sport's event documents and the provider's
        declared sport configuration.

    Raises
    ------
    TonybetScrapeError
        If the landing coupon cannot be opened or no sport requests events.
    """
    page = context.new_page()
    page.set_default_timeout(timeout_ms)
    try:
        capture = _CouponCapture(page, url, timeout_ms)
        capture.walk()
        return capture.payload()
    finally:
        page.close()


def _record_landing(holder: dict[str, Any]) -> Callable[[Any], None]:
    """
    Build a response listener that keeps the landing coupon's own payloads.

    Parameters
    ----------
    holder : dict[str, Any]
        Mutable mapping the listener stores the payload texts in.

    Returns
    -------
    Callable[[Any], None]
        Listener suitable for a Playwright response event.
    """

    def listener(response: Any) -> None:
        """
        Keep the sport configuration, line menu, and event list of the coupon.

        Parameters
        ----------
        response : Any
            Playwright response the page produced.
        """
        _keep_payload(holder, CONFIG_PAYLOAD_KEY, response, SPORT_CONFIG_PATH)
        _keep_payload(holder, LINE_MENU_PAYLOAD_KEY, response, LINE_MENU_PATH)
        _keep_payload(holder, EVENT_PAYLOAD_KEY, response, EVENT_LIST_PATH)

    return listener


def _record_events(holder: dict[str, Any]) -> Callable[[Any], None]:
    """
    Build a response listener that keeps the first event list of a coupon.

    Parameters
    ----------
    holder : dict[str, Any]
        Mutable mapping the listener stores the payload text in.

    Returns
    -------
    Callable[[Any], None]
        Listener suitable for a Playwright response event.

    Note
    ----
    Only the first payload per coupon is kept: a coupon refreshes its prices,
    and a later refresh would describe the same events.
    """

    def listener(response: Any) -> None:
        """
        Keep the first priced event payload the coupon requests.

        Parameters
        ----------
        response : Any
            Playwright response the page produced.
        """
        _keep_payload(holder, EVENT_PAYLOAD_KEY, response, EVENT_LIST_PATH)

    return listener


def _keep_payload(holder: dict[str, Any], key: str, response: Any, marker: str) -> None:
    """
    Store the text of the first response whose URL holds a marker.

    Parameters
    ----------
    holder : dict[str, Any]
        Mutable mapping the payload text is stored in.
    key : str
        Holder key the payload text is stored under.
    response : Any
        Playwright response the page produced.
    marker : str
        Path fragment identifying the endpoint the payload is read from.
    """
    if marker not in response.url or key in holder:
        return
    try:
        holder[key] = response.text()
    except PlaywrightError:
        return


def _is_event_list(response: Any) -> bool:
    """
    Report whether a response is the priced event list of the open coupon.

    Parameters
    ----------
    response : Any
        Playwright response the page produced.

    Returns
    -------
    bool
        True when the response comes from the provider's event endpoint.
    """
    return EVENT_LIST_PATH in response.url


def _sport_document(body: Any, alias: str) -> dict[str, Any] | None:
    """
    Read one coupon's captured event list as a sport document.

    Parameters
    ----------
    body : Any
        Captured response text of the coupon, if any.
    alias : str
        Provider sport alias the coupon was opened at.

    Returns
    -------
    dict[str, Any] or None
        Document holding the coupon's events and referenced objects, or None
        when the coupon returned no readable events.
    """
    document = _decode_document(body)
    if document is None:
        return None
    items = document.get(ITEMS_KEY)
    if not isinstance(items, list) or not items:
        return None
    return {
        ALIAS_FIELD: alias,
        ITEMS_KEY: items,
        RELATIONS_KEY: _relations(document),
    }


def _decode_document(body: Any) -> dict[str, Any] | None:
    """
    Read a captured response body into the data document it wraps.

    Parameters
    ----------
    body : Any
        Captured response text, if any.

    Returns
    -------
    dict[str, Any] or None
        Data document of the response, or None when it is absent, is not JSON,
        or does not wrap an object.
    """
    if not body:
        return None
    try:
        message = json.loads(body)
    except json.JSONDecodeError:
        return None
    if not isinstance(message, dict):
        return None
    data = message.get("data")
    return data if isinstance(data, dict) else None


def _relations(document: dict[str, Any]) -> dict[str, Any]:
    """
    Read the referenced objects of a coupon document.

    Parameters
    ----------
    document : dict[str, Any]
        Data document of one coupon.

    Returns
    -------
    dict[str, Any]
        Referenced objects by relation name, empty when the document holds
        none.
    """
    relations = document.get(RELATIONS_KEY)
    return relations if isinstance(relations, dict) else {}


def _menu_alias(entry: Any) -> str:
    """
    Read the coupon alias of one sport the line menu announces.

    Parameters
    ----------
    entry : Any
        One entry of the line menu's sport list.

    Returns
    -------
    str
        The alias to walk, or an empty string when the entry is not a real
        sport currently offering events.
    """
    if not isinstance(entry, dict) or entry.get(SPORT_CUSTOM_FIELD):
        return ""
    if not (entry.get(SPORT_EVENT_COUNT_FIELD) or 0):
        return ""
    alias = entry.get(SPORT_ALIAS_FIELD)
    return alias if isinstance(alias, str) else ""


def _route_alias(url: str) -> str:
    """
    Read the provider sport alias a coupon URL ends with.

    Parameters
    ----------
    url : str
        Coupon URL.

    Returns
    -------
    str
        Last path segment of the URL, which is the coupon's sport alias.
    """
    return urlsplit(url).path.rstrip("/").rpartition("/")[2]


def _sport_coupon_url(base_url: str, alias: str) -> str:
    """
    Build the coupon URL of one sport.

    Parameters
    ----------
    base_url : str
        Coupon URL the walk started from.
    alias : str
        Provider sport alias to build the route for.

    Returns
    -------
    str
        Coupon URL of the sport, keeping the locale prefix of the capture URL.
    """
    parts = urlsplit(base_url)
    prefix = parts.path.rstrip("/").rpartition("/")[0]
    return f"{parts.scheme}://{parts.netloc}{prefix}/{alias}"

