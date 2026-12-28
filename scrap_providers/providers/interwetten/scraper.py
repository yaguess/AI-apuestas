"""Read-only Playwright capture of Interwetten's public pre-match coupons.

Interwetten renders its sportsbook as a server-rendered application whose
competition pages are filled from the provider's own JSON endpoint. Plain HTTP
clients are answered with a 403 by the site's edge protection, and the endpoint
rejects a request from Playwright's API request context for the same reason, so
the capture renders the sportsbook once in Chromium and then asks the endpoint
from inside that page, where the session cookies the site issued apply.

The sportsbook navigation declares every competition the site prices, and each
competition document holds the events of that competition with the market the
provider itself declares as the main one. The capture therefore reads the
competition identifiers from the rendered navigation and keeps the document each
one answers with, which covers every sport the navigation lists.

Capturing stops at the JSON checkpoint: the merged payload is written verbatim
and parsing plus storage are a later step that reads the file this module
returns.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from playwright.sync_api import BrowserContext, Page
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from ...common_functions.browser import IMAGE_FREE_ARGUMENTS
from ...common_functions.constants import DEFAULT_TIMEOUT_MS, USER_AGENT
from .errors import InterwettenError
from .parser import LEAGUES_SECTION
from .storage import save_raw_json

# What: Interwetten public pre-match sportsbook.
# Use case: Default navigation target for live captures; the competition
# identifiers are read from the navigation this page renders.
# Format: Absolute HTTPS URL.
DEFAULT_URL = "https://www.interwetten.es/es/apuestas-deportivas"

# What: Origin the sportsbook and its competition endpoint are served from.
# Business rule: The endpoint is only reachable on the site's own origin, so the
# competition URL is built from this origin.
# Format: Absolute HTTPS origin without a trailing slash.
SPORTSBOOK_ORIGIN = "https://www.interwetten.es"

# What: Path of the endpoint publishing one competition document.
# Business rule: Only this endpoint publishes the pre-match event documents the
# parser reads, so no other traffic is retained.
# Format: Absolute path fragment.
LEAGUE_ENDPOINT_PATH = "/v2/es/web/sportsbook/league"

# What: Country parameter the site sends with every competition request.
# Business rule: The endpoint answers a request whose country differs from the
# site's own market with an HTTP 500, so the site's market country is replayed.
# Format: Uppercase ISO 3166-1 alpha-3 country code.
MARKET_COUNTRY_ID = "ESP"

# What: Pattern of a competition route in the rendered navigation.
# Business rule: The navigation is the only way to learn which competitions the
# site prices, so identifiers are discovered from the page rather than guessed.
# Format: Regular expression whose first group is the provider competition id.
LEAGUE_LINK_PATTERN = re.compile(r"/l/(?P<league_id>\d+)/")

# What: Locale and timezone asked of the captured browser.
# Business rule: Competition labels and prices must match the Spanish market the
# quotes describe.
# Format: Dict of Playwright browser-context options.
CAPTURE_CONTEXT_SETTINGS = {"locale": "es-ES", "timezone_id": "Europe/Madrid"}

# What: Viewport asked of the captured browser.
# Business rule: The navigation renders its competition links only at a desktop
# width.
# Format: Dict with the pixel width and height of the page.
COUPON_VIEWPORT = {"width": 1440, "height": 1200}

# What: Longest wait for the competition navigation after the page opens.
# Business rule: The navigation normally arrives with the document itself; a slow
# page still gets this long to show it.
# Units: Milliseconds.
LANDING_SETTLE_MS = 9_000

# What: Pause between two reads of the competition navigation.
# Business rule: Short enough to move on as soon as the navigation is complete.
# Units: Milliseconds.
NAVIGATION_POLL_MS = 500

# What: Equal consecutive reads that mean the navigation is complete.
# Business rule: A navigation still being filled must not be taken as the whole
# programme, so its competitions have to stay unchanged for about a second.
# Units: Count of reads.
NAVIGATION_STABLE_READS = 3

# What: Competition documents requested at the same time.
# Business rule: A page normally requests a few documents side by side; staying
# at that level shortens the walk without a burst of requests.
# Units: Count of requests.
PARALLEL_REQUESTS = 4

# What: Script asking the page for every competition document.
# Business rule: The endpoint refuses a request made outside the rendered page,
# so the documents are fetched with the page's own session and credentials.
# Format: JavaScript source evaluated in the page with a list of URLs and the
# number of simultaneous requests; answers keep the order of the URLs.
_COMPETITION_FETCH_SCRIPT = """
async ([urls, parallel]) => {
  const documents = new Array(urls.length);
  let next = 0;
  const worker = async () => {
    while (next < urls.length) {
      const index = next++;
      const url = urls[index];
      try {
        const response = await fetch(url, {
          credentials: 'include',
          headers: { Accept: 'application/json' },
        });
        documents[index] = { url: url, status: response.status, body: await response.text() };
      } catch (error) {
        documents[index] = { url: url, status: 0, body: '' };
      }
    }
  };
  await Promise.all(Array.from({ length: parallel }, worker));
  return documents;
}
"""


class InterwettenScrapeError(InterwettenError):
    """A live capture failed or returned no trustworthy payload."""


def scrape_interwetten(
    *,
    data_dir: Path,
    headless: bool = True,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str = DEFAULT_URL,
) -> tuple[Path, str]:
    """
    Capture public Interwetten competition documents and save the raw payload.

    Parameters
    ----------
    data_dir : Path
        Root directory for raw captures.
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        Interwetten sportsbook URL to discover the competition navigation from.

    Returns
    -------
    tuple[Path, str]
        Saved raw payload path and the URL the capture started from.

    Raises
    ------
    InterwettenScrapeError
        If the sportsbook cannot be opened or no competition yields a usable
        payload.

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
    Render the sportsbook and merge the competition documents it declares.

    Parameters
    ----------
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        Interwetten sportsbook URL to discover the competition navigation from.

    Returns
    -------
    str
        Merged JSON payload holding each captured competition document.

    Raises
    ------
    InterwettenScrapeError
        If the sportsbook cannot be opened or no competition answers.
    """
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless, args=IMAGE_FREE_ARGUMENTS)
        try:
            context = browser.new_context(
                user_agent=USER_AGENT,
                viewport=COUPON_VIEWPORT,
                **CAPTURE_CONTEXT_SETTINGS,
            )
            return _capture_competitions(context, url, timeout_ms)
        finally:
            browser.close()


def _capture_competitions(context: BrowserContext, url: str, timeout_ms: int) -> str:
    """
    Visit the document of every competition the navigation declares.

    Parameters
    ----------
    context : BrowserContext
        Browser context the capture page is created in.
    url : str
        Interwetten sportsbook URL to discover the competition navigation from.
    timeout_ms : int
        Maximum wait in milliseconds for navigation.

    Returns
    -------
    str
        Merged JSON payload holding each captured competition document.

    Raises
    ------
    InterwettenScrapeError
        If the sportsbook cannot be opened, declares no competition, or no
        competition answers with a document holding events.
    """
    page = context.new_page()
    page.set_default_timeout(timeout_ms)
    try:
        _open_sportsbook(page, url, timeout_ms)
        league_ids = _settled_league_ids(page)
        if not league_ids:
            raise InterwettenScrapeError("No public competition routes were discovered")
        documents = _league_documents(page, league_ids)
    finally:
        page.close()
    if not documents:
        raise InterwettenScrapeError("No competition returned a priced payload")
    return json.dumps({LEAGUES_SECTION: documents}, ensure_ascii=False)


def _open_sportsbook(page: Page, url: str, timeout_ms: int) -> None:
    """
    Open the sportsbook.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    url : str
        Interwetten sportsbook URL to open.
    timeout_ms : int
        Maximum wait in milliseconds for navigation.

    Raises
    ------
    InterwettenScrapeError
        If the sportsbook cannot be opened.
    """
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    except PlaywrightError as exc:
        raise InterwettenScrapeError(
            f"Could not open the Interwetten sportsbook {url}: {exc}"
        ) from exc


def _settled_league_ids(page: Page) -> list[str]:
    """
    Read the declared competitions once the navigation stops changing.

    Parameters
    ----------
    page : Page
        Page holding the competition navigation.

    Returns
    -------
    list[str]
        Provider competition identifiers in navigation order, as last read when
        the navigation settled or the longest wait ran out.
    """
    league_ids = _league_ids(page)
    equal_reads = 1
    for _ in range(LANDING_SETTLE_MS // NAVIGATION_POLL_MS):
        if league_ids and equal_reads >= NAVIGATION_STABLE_READS:
            break
        page.wait_for_timeout(NAVIGATION_POLL_MS)
        latest = _league_ids(page)
        equal_reads = equal_reads + 1 if latest == league_ids else 1
        league_ids = latest
    return league_ids


def _league_ids(page: Page) -> list[str]:
    """
    Read the identifiers of the competitions the navigation declares.

    Parameters
    ----------
    page : Page
        Page holding the rendered competition navigation.

    Returns
    -------
    list[str]
        Provider competition identifiers in navigation order, without repeats.

    Note
    ----
    The navigation is shared by every sport, so the identifiers it lists cover
    the whole pre-match programme rather than the sport currently displayed.
    """
    hrefs = page.locator("a").evaluate_all(
        "elements => elements.map(element => element.getAttribute('href')).filter(Boolean)"
    )
    found: list[str] = []
    for href in hrefs:
        match = LEAGUE_LINK_PATTERN.search(href)
        if match is not None:
            found.append(match.group("league_id"))
    return list(dict.fromkeys(found))


def _league_documents(page: Page, league_ids: list[str]) -> dict[str, Any]:
    """
    Fetch the document of every declared competition from inside the page.

    Parameters
    ----------
    page : Page
        Page holding the session the requests are made with.
    league_ids : list[str]
        Provider competition identifiers to fetch.

    Returns
    -------
    dict[str, Any]
        Captured competition document by competition identifier.

    Note
    ----
    A competition can be withdrawn, answer with an error, or hold no event; such
    a competition is skipped so the remaining ones are still captured.
    """
    urls = [_league_url(league_id) for league_id in league_ids]
    answers = page.evaluate(_COMPETITION_FETCH_SCRIPT, [urls, PARALLEL_REQUESTS])
    documents: dict[str, Any] = {}
    for league_id, answer in zip(league_ids, answers, strict=True):
        document = _document_of(answer)
        if document is not None:
            documents[league_id] = document
    return documents


def _league_url(league_id: str) -> str:
    """
    Build the document URL of one declared competition.

    Parameters
    ----------
    league_id : str
        Provider competition identifier.

    Returns
    -------
    str
        Absolute competition URL the app itself uses for that competition.
    """
    return (
        f"{SPORTSBOOK_ORIGIN}{LEAGUE_ENDPOINT_PATH}"
        f"?countryId={MARKET_COUNTRY_ID}&leagueId={league_id}"
    )


def _document_of(answer: dict[str, Any]) -> dict[str, Any] | None:
    """
    Read one answer into the competition document it holds.

    Parameters
    ----------
    answer : dict[str, Any]
        Answer the page produced, holding its status and body.

    Returns
    -------
    dict[str, Any] or None
        The competition document, or None when the request failed, the endpoint
        refused it, or the document holds no event.
    """
    if answer.get("status") != 200:
        return None
    try:
        document = json.loads(answer.get("body") or "")
    except json.JSONDecodeError:
        return None
    if not isinstance(document, dict) or not document.get("events"):
        return None
    return document

