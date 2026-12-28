"""Read-only Playwright capture of LeoVegas' public pre-match coupons.

LeoVegas serves its sportsbook as a single-page application on top of the
platform's offering API: the coupon the browser renders asks that API for the
sport or competition it displays, and the API answers with the events and prices
of that listing. The landing coupon also makes the app request the provider's own
sport declaration, a tree of sports and competitions in which every group that
currently has events carries the key the API addresses it by.

The capture therefore reproduces the app's own navigation: it opens the football
coupon, reads the declaration the app itself requested, and asks the same
endpoint for the coupon of every declared sport and every declared competition,
using the same URL shape and parameters the app itself uses when a coupon is
opened. A sport's own coupon and its competitions do not overlap, so walking both
is what makes the capture complete.

Capturing stops at the JSON checkpoint: the payload of every coupon is written
verbatim under the coupon path it belongs to, and parsing plus storage are a
later step that reads the file this module returns.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from playwright.sync_api import BrowserContext, Page
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from ...common_functions.browser import IMAGE_FREE_ARGUMENTS
from ...common_functions.constants import DEFAULT_TIMEOUT_MS, USER_AGENT
from .errors import LeovegasError
from .parser import COUPONS_SECTION
from .storage import save_raw_json

# What: LeoVegas public pre-match football coupon.
# Use case: Default navigation target for live captures; the coupons of the walk
# are derived from the declaration this coupon makes the app request.
# Format: Absolute HTTPS URL.
DEFAULT_URL = "https://www.leovegas.es/apuestas-deportivas/futbol"

# What: Base URL of the platform endpoint serving coupons and declarations.
# Business rule: Only this origin publishes the priced documents the parser
# reads, so no other traffic is retained.
# Format: Absolute HTTPS URL without a trailing slash.
OFFERING_API = "https://eu.offering-api.kambicdn.com/offering/v2018/leoes"

# What: Path of the document declaring the sports and competitions on offer.
# Business rule: The declaration names every listing and the key the coupon
# endpoint addresses it by, so the walk never guesses a listing.
# Format: Absolute path fragment.
SPORT_DECLARATION_PATH = "/group.json"

# What: Path template of a coupon.
# Business rule: One coupon holds the events a listing prices, which is the
# breadth the capture needs; the listing path fills the placeholder.
# Format: Absolute path with a ``{path}`` placeholder.
COUPON_PATH_TEMPLATE = "/listView/{path}/matches.json"

# What: Query parameters the app sends with a coupon request.
# Business rule: The endpoint rejects a request that omits the market, language,
# or price-combining parameters the app uses, so they are replayed verbatim.
# Format: URL query string.
COUPON_QUERY = (
    "channel_id=1&client_id=200&lang=es_ES&market=ES"
    "&useCombined=true&useCombinedLive=true"
)

# What: Query parameters the app sends with the sport declaration request.
# Business rule: The declaration is served for one market and language, so the
# walk replays exactly those parameters.
# Format: URL query string.
DECLARATION_QUERY = "channel_id=1&client_id=200&lang=es_ES&market=ES"

# What: Key of the declaration document holding the tree of listings.
# Business rule: The walk starts from this tree, whose entries carry the keys the
# coupon endpoint is addressed by.
# Format: Lowercase object key.
DECLARATION_ROOT_KEY = "group"

# What: Field holding the child groups of one declaration node.
# Business rule: A sport declares its countries and competitions this way, and a
# country declares its competitions.
# Format: Lowercase object key.
CHILDREN_KEY = "groups"

# What: Field holding a listing's coupon key inside the declaration.
# Business rule: This key is the value a coupon path is built from, so a declared
# listing without it cannot be walked.
# Format: Lowercase camel-case object key.
SPORT_KEY_FIELD = "termKey"

# What: Field declaring how many events a listing currently holds.
# Business rule: A listing without a count offers nothing to capture, so the
# walk skips it instead of asking the endpoint for an empty coupon.
# Format: Lowercase camel-case object key.
EVENT_COUNT_FIELD = "eventCount"

# What: Greatest number of path levels a coupon is addressed by, sport included.
# Business rule: The platform addresses a coupon by sport and up to two further
# levels, so a deeper declaration group has no coupon of its own.
# Format: Integer level count.
MAX_CHAIN_LENGTH = 3

# What: Path segment meaning "every value of this level".
# Business rule: The endpoint requires a coupon path to name all its levels, so
# levels a listing does not split by are filled with this segment.
# Format: Lowercase path segment.
ALL_SEGMENT = "all"

# What: Separator between the levels of a coupon path.
# Business rule: The path is both the URL suffix and the capture key of the
# coupon, so both read the same way.
# Format: Single forward slash.
CHAIN_SEPARATOR = "/"

# What: Longest wait for the app to request its sport declaration.
# Business rule: The app requests it after the shell renders, which takes far
# longer on a busy computer; the wait ends as soon as the declaration arrives.
# Units: Milliseconds.
DECLARATION_TIMEOUT_MS = 60_000

# What: Interval between checks that the declaration has arrived.
# Format: Whole milliseconds.
DECLARATION_POLL_MS = 500

# What: Locale and timezone asked of the captured browser.
# Business rule: Coupon labels and prices must match the Spanish market the
# quotes describe.
# Format: Dict of Playwright browser-context options.
CAPTURE_CONTEXT_SETTINGS = {"locale": "es-ES", "timezone_id": "Europe/Madrid"}

# What: Viewport asked of the captured browser.
# Business rule: The coupon renders its navigation only at a desktop width.
# Format: Dict with the pixel width and height of the page.
COUPON_VIEWPORT = {"width": 1440, "height": 1200}


class LeovegasScrapeError(LeovegasError):
    """A live capture failed or returned no trustworthy payload."""


def scrape_leovegas(
    *,
    data_dir: Path,
    headless: bool = True,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str = DEFAULT_URL,
) -> tuple[Path, str]:
    """
    Capture public LeoVegas pre-match coupons and save the raw payload.

    Parameters
    ----------
    data_dir : Path
        Root directory for raw captures.
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and the coupon requests.
    url : str
        LeoVegas coupon URL the walk starts from.

    Returns
    -------
    tuple[Path, str]
        Saved raw payload path and the URL the capture started from.

    Raises
    ------
    LeovegasScrapeError
        If the coupon cannot be opened or no listing yields a usable payload.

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
    Render the coupon navigation and merge the coupon documents it declares.

    Parameters
    ----------
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and the coupon requests.
    url : str
        LeoVegas coupon URL the walk starts from.

    Returns
    -------
    str
        Merged JSON payload holding each captured coupon document.

    Raises
    ------
    LeovegasScrapeError
        If the landing coupon cannot be opened or no coupon returns a payload.
    """
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless, args=IMAGE_FREE_ARGUMENTS)
        try:
            context = browser.new_context(
                user_agent=USER_AGENT,
                viewport=COUPON_VIEWPORT,
                **CAPTURE_CONTEXT_SETTINGS,
            )
            return _capture_coupons(context, url, timeout_ms)
        finally:
            browser.close()


def _capture_coupons(context: BrowserContext, url: str, timeout_ms: int) -> str:
    """
    Visit the coupon of every declared listing and collect its document.

    Parameters
    ----------
    context : BrowserContext
        Browser context the landing page is created in.
    url : str
        LeoVegas coupon URL the walk starts from.
    timeout_ms : int
        Maximum wait in milliseconds for navigation.

    Returns
    -------
    str
        Merged JSON payload holding each captured coupon document.

    Raises
    ------
    LeovegasScrapeError
        If the landing coupon cannot be opened, declares no listing, or no
        coupon returns a document with events.
    """
    page = context.new_page()
    page.set_default_timeout(timeout_ms)
    try:
        declaration = _fetch_declaration(page, url, timeout_ms)
        chains = _declared_chains(declaration)
        if not chains:
            raise LeovegasScrapeError("The provider declared no listing to capture")
        coupons = _coupon_documents(context, chains)
    finally:
        page.close()
    if not coupons:
        raise LeovegasScrapeError("No coupon returned a priced payload")
    return json.dumps({COUPONS_SECTION: coupons}, ensure_ascii=False)


def _fetch_declaration(page: Page, url: str, timeout_ms: int) -> Any:
    """
    Open the landing coupon and read the sport declaration it requests.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    url : str
        LeoVegas coupon URL to open.
    timeout_ms : int
        Maximum wait in milliseconds for navigation.

    Returns
    -------
    Any
        Decoded sport declaration, or None when the app requested none.

    Raises
    ------
    LeovegasScrapeError
        If the coupon cannot be opened.
    """
    holder: dict[str, Any] = {}
    listener = _record_declaration(holder)
    page.on("response", listener)
    try:
        _open_landing(page, url, timeout_ms)
        _await_declaration(page, holder)
    finally:
        page.remove_listener("response", listener)
    return _decode_payload(holder.get("body"))


def _open_landing(page: Page, url: str, timeout_ms: int) -> None:
    """
    Open the landing coupon.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    url : str
        LeoVegas coupon URL to open.
    timeout_ms : int
        Maximum wait in milliseconds for navigation.

    Raises
    ------
    LeovegasScrapeError
        If the coupon cannot be opened.
    """
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    except PlaywrightError as exc:
        raise LeovegasScrapeError(f"Could not open the LeoVegas coupon {url}: {exc}") from exc


def _await_declaration(page: Page, holder: dict[str, Any]) -> None:
    """
    Wait until the landing coupon has received its sport declaration.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    holder : dict[str, Any]
        Mapping the response listener stores the declaration body in.
    """
    waited = 0
    while "body" not in holder and waited < DECLARATION_TIMEOUT_MS:
        page.wait_for_timeout(DECLARATION_POLL_MS)
        waited += DECLARATION_POLL_MS


def _record_declaration(holder: dict[str, Any]) -> Callable[[Any], None]:
    """
    Build a response listener that keeps the sport declaration.

    Parameters
    ----------
    holder : dict[str, Any]
        Mutable mapping the listener stores the declaration body in.

    Returns
    -------
    Callable[[Any], None]
        Listener suitable for a Playwright response event.
    """

    def listener(response: Any) -> None:
        """
        Keep the first sport declaration the landing coupon requests.

        Parameters
        ----------
        response : Any
            Playwright response the page produced.
        """
        if SPORT_DECLARATION_PATH not in response.url or "body" in holder:
            return
        try:
            holder["body"] = response.text()
        except Exception:
            return

    return listener


def _decode_payload(body: Any) -> Any:
    """
    Read a captured response body into the document it holds.

    Parameters
    ----------
    body : Any
        Captured response text.

    Returns
    -------
    Any
        Decoded document, or None when the body is absent or not JSON.
    """
    if not isinstance(body, str) or not body:
        return None
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return None


def _declared_chains(declaration: Any) -> list[str]:
    """
    Read the coupon path of every listing a captured declaration describes.

    Parameters
    ----------
    declaration : Any
        Decoded sport declaration of the provider.

    Returns
    -------
    list[str]
        Coupon paths in declaration order, without repeats.
    """
    root = declaration.get(DECLARATION_ROOT_KEY) if isinstance(declaration, dict) else None
    nodes = root.get(CHILDREN_KEY) if isinstance(root, dict) else None
    if not isinstance(nodes, list):
        return []
    declared = [chain for node in nodes for chain in _node_chains(node, [])]
    return list(dict.fromkeys(declared))


def _node_chains(node: Any, prefix: list[str]) -> Iterator[str]:
    """
    Yield the coupon path of one declaration node and of its descendants.

    Parameters
    ----------
    node : Any
        One declaration node, such as a sport or a competition.
    prefix : list[str]
        Coupon levels of the parent nodes, from the sport down.

    Returns
    -------
    Iterator[str]
        Coupon paths, joined with the chain separator, of the node and of every
        descendant that declares events.

    Note
    ----
    A sport always yields its own coupon, because the coupon of a sport and the
    coupons of its competitions do not describe the same events. A deeper node
    yields one only when it declares events and still fits the levels a coupon
    path is addressed by.
    """
    if not isinstance(node, dict):
        return
    key = node.get(SPORT_KEY_FIELD)
    chain = prefix + [key] if isinstance(key, str) and key else prefix
    if chain and (not prefix or node.get(EVENT_COUNT_FIELD)):
        yield CHAIN_SEPARATOR.join(chain)
    if len(chain) >= MAX_CHAIN_LENGTH:
        return
    for child in node.get(CHILDREN_KEY) or []:
        yield from _node_chains(child, chain)


def _coupon_documents(context: BrowserContext, chains: list[str]) -> dict[str, Any]:
    """
    Collect the coupon document of every declared listing.

    Parameters
    ----------
    context : BrowserContext
        Browser context the requests are made in.
    chains : list[str]
        Coupon paths to visit, in declaration order.

    Returns
    -------
    dict[str, Any]
        Captured coupon document by coupon path.

    Note
    ----
    A coupon can be unavailable, time out, or offer no event; such a coupon is
    skipped so the remaining listings are still captured.
    """
    coupons: dict[str, Any] = {}
    for chain in chains:
        document = _coupon_document(context, chain)
        if document is not None:
            coupons[chain] = document
    return coupons


def _coupon_document(context: BrowserContext, chain: str) -> dict[str, Any] | None:
    """
    Capture the coupon document of one declared listing.

    Parameters
    ----------
    context : BrowserContext
        Browser context the request is made in.
    chain : str
        Coupon path the listing is addressed by.

    Returns
    -------
    dict[str, Any] or None
        The captured coupon document, or None when the request fails, answers
        with an error, or holds no event.
    """
    try:
        response = context.request.get(_coupon_url(chain))
    except PlaywrightError:
        return None
    if response.status != 200:
        return None
    document = _decode_payload(response.text())
    if not isinstance(document, dict) or not document.get("events"):
        return None
    return document


def _coupon_url(chain: str) -> str:
    """
    Build the coupon URL of one declared listing path.

    Parameters
    ----------
    chain : str
        Coupon path the listing is addressed by.

    Returns
    -------
    str
        Absolute coupon URL the app itself uses for that listing.
    """
    levels = chain.split(CHAIN_SEPARATOR)
    padded = levels + [ALL_SEGMENT] * (MAX_CHAIN_LENGTH - len(levels))
    path = CHAIN_SEPARATOR.join(padded + [ALL_SEGMENT])
    return f"{OFFERING_API}{COUPON_PATH_TEMPLATE.format(path=path)}?{COUPON_QUERY}"

