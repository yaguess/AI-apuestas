"""Read-only Playwright capture of a sportsbook built on the Altenar platform.

The platform's feed refuses requests made outside the sportsbook page, so the
capture opens that public page once and asks the feed from inside it. The sport
menu declares every sport; one request per sport then lists all its pre-match
events with their headline markets.

Headline markets can leave a result out: ice hockey and boxing publish the
three-way result, and rugby its winner, only on the match page. The documents of
those matches are therefore read too, as opening the match would.

Capturing stops at the JSON checkpoint; parsing and storage are a later step.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, sync_playwright

from ..browser import IMAGE_FREE_ARGUMENTS
from ..constants import USER_AGENT
from ..storage import save_raw_json
from .markets import result_market
from .site import AltenarSite

# What: Address of the feed every site of the platform reads.
# Business rule: ``{endpoint}`` is the document asked for and ``{integration}``
# the site; the other parameters are the ones the Spanish sites send.
# Format: HTTPS URL template.
FEED_URL = (
    "https://sb2frontend-altenar2.biahosted.com/api/widget/{endpoint}"
    "?culture=es-ES&timezoneOffset=-60&integration={integration}"
    "&deviceType=1&numFormat=en-GB&countryCode=ES"
)

# What: Keys of the capture file.
# Business rule: The capture writes these keys and the parser reads them. The
# capture time is kept so an offline parse drops the same started matches.
# Format: Lowercase object keys.
CAPTURED_AT_KEY = "captured_at"
MENU_KEY = "menu"
EVENTS_KEY = "events"
DETAILS_KEY = "details"

# What: Sports whose match page can add a result to the headline markets.
# Business rule: Rugby union (5), boxing (11), ice hockey (16), MMA (40), and
# rugby league (82). Reading every match page would only repeat known prices.
# Format: Frozenset of platform sport type ids.
DETAIL_SPORT_TYPES = frozenset({5, 11, 16, 40, 82})

# What: Requests made to the feed at the same time.
# Business rule: A page normally asks for a few documents side by side.
# Units: Count of requests.
PARALLEL_REQUESTS = 4

# What: Pause after the page opens.
# Business rule: Lets redirects of the page finish, which would cancel requests.
# Units: Milliseconds.
PAGE_SETTLE_MS = 1_500

# What: Pause before asking again for documents that failed.
# Business rule: Long enough for a passing network fault to clear.
# Units: Milliseconds.
RETRY_PAUSE_MS = 2_000

# What: Locale and timezone asked of the captured browser.
# Business rule: Names and prices must match the Spanish market.
# Format: Dict of Playwright browser-context options.
CONTEXT_SETTINGS = {"locale": "es-ES", "timezone_id": "Europe/Madrid"}

# What: Script asking the page for a list of feed documents.
# Business rule: The feed only answers the sportsbook page itself.
# Format: JavaScript source; answers of [status, body] keep the URL order, and
# status 0 is a network fault.
_FETCH_SCRIPT = """
async ([urls, parallel, timeoutMs]) => {
  const answers = new Array(urls.length);
  let next = 0;
  const worker = async () => {
    while (next < urls.length) {
      const index = next++;
      try {
        const response = await fetch(urls[index], { signal: AbortSignal.timeout(timeoutMs) });
        answers[index] = [response.status, await response.text()];
      } catch (error) {
        answers[index] = [0, ''];
      }
    }
  };
  await Promise.all(Array.from({ length: parallel }, worker));
  return answers;
}
"""


def capture_site(
    site: AltenarSite,
    *,
    data_dir: Path,
    headless: bool,
    timeout_ms: int,
    url: str,
) -> tuple[Path, str]:
    """
    Capture the public pre-match events of a site and save the raw payload.

    Parameters
    ----------
    site : AltenarSite
        Sportsbook to capture.
    data_dir : Path
        Root directory for raw captures.
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for the page and for each document.
    url : str
        Sportsbook page to open.

    Returns
    -------
    tuple[Path, str]
        Saved raw payload path and the URL the capture started from.

    Note
    ----
    The site's ``scrape_error`` is raised when the page or the feed refuses the
    visit, or when a sport cannot be read.
    """
    captured_at = datetime.now(timezone.utc)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless, args=IMAGE_FREE_ARGUMENTS)
        try:
            context = browser.new_context(user_agent=USER_AGENT, **CONTEXT_SETTINGS)
            feed = _Feed(site, context.new_page(), timeout_ms)
            documents = feed.read(url)
        finally:
            browser.close()
    payload = json.dumps({CAPTURED_AT_KEY: captured_at.isoformat(), **documents}, ensure_ascii=False)
    return save_raw_json(data_dir, payload, captured_at, provider=site.provider), url


class _Feed:
    """
    Reader of one site's feed from inside its sportsbook page.

    Parameters
    ----------
    site : AltenarSite
        Sportsbook to read.
    page : Page
        Browser page the requests are made from.
    timeout_ms : int
        Maximum wait in milliseconds for the page and for each document.
    """

    def __init__(self, site: AltenarSite, page: Page, timeout_ms: int) -> None:
        self._site = site
        self._page = page
        self._timeout_ms = timeout_ms

    def read(self, url: str) -> dict[str, Any]:
        """
        Collect the menu, the event lists, and the match pages needed.

        Parameters
        ----------
        url : str
            Sportsbook page to open.

        Returns
        -------
        dict[str, Any]
            Documents under the keys of the capture file.

        Raises
        ------
        self._site.scrape_error
            If the browser loses the page, or a required document is missing.
        """
        try:
            self._open(url)
            menu = self._required(["GetSportMenu"], ["&period=0"])[0]
            sport_ids = self._sport_ids(menu)
            events = self._required(
                ["GetEvents"] * len(sport_ids),
                [f"&eventCount=0&sportId={sport_id}" for sport_id in sport_ids],
            )
            details = self._details(events)
        except PlaywrightError as exc:
            raise self._site.scrape_error(f"{self._site.name} capture failed: {exc}") from exc
        return {
            MENU_KEY: menu,
            EVENTS_KEY: dict(zip(map(str, sport_ids), events, strict=True)),
            DETAILS_KEY: details,
        }

    def _open(self, url: str) -> None:
        """
        Open the sportsbook page.

        Parameters
        ----------
        url : str
            Sportsbook page to open.

        Raises
        ------
        self._site.scrape_error
            If the site refuses the page.
        """
        response = self._page.goto(url, wait_until="domcontentloaded", timeout=self._timeout_ms)
        if response is not None and not response.ok:
            raise self._site.scrape_error(
                f"{self._site.name} answered its sportsbook page with {response.status}"
            )
        self._page.wait_for_timeout(PAGE_SETTLE_MS)

    def _sport_ids(self, menu: dict[str, Any]) -> list[int]:
        """
        Read the sports in scope the menu declares.

        Parameters
        ----------
        menu : dict[str, Any]
            Sport menu document.

        Returns
        -------
        list[int]
            Site sport ids in menu order.

        Raises
        ------
        self._site.scrape_error
            If the menu declares no sport in scope.
        """
        sport_ids = [
            sport["id"]
            for sport in menu.get("sports") or []
            if self._site.sport_in_scope(sport.get("typeId"), sport.get("name"))
        ]
        if not sport_ids:
            raise self._site.scrape_error(f"{self._site.name} declared no sport in scope")
        return sport_ids

    def _details(self, events: list[dict[str, Any]]) -> dict[str, Any]:
        """
        Read the match pages whose results the event lists leave out.

        Parameters
        ----------
        events : list[dict[str, Any]]
            Event-list documents.

        Returns
        -------
        dict[str, Any]
            Match documents by platform event id.

        Note
        ----
        A match can be withdrawn meanwhile, so a missing document is reported
        on standard error and the match keeps its headline markets.
        """
        extra_types = self._site.extra_detail_sport_types
        event_ids = [
            event_id for document in events for event_id in detail_event_ids(document, extra_types)
        ]
        answers = self._fetch(
            ["GetEventDetails"] * len(event_ids),
            [f"&eventId={event_id}" for event_id in event_ids],
        )
        documents = [_document(answer) for answer in answers]
        missing = documents.count(None)
        if missing:
            print(
                f"WARNING: {self._site.name}: {missing} of {len(event_ids)} match pages not read.",
                file=sys.stderr,
            )
        return {
            str(event_id): document
            for event_id, document in zip(event_ids, documents, strict=True)
            if document is not None
        }

    def _required(self, endpoints: list[str], queries: list[str]) -> list[dict[str, Any]]:
        """
        Read documents the capture is not complete without.

        Parameters
        ----------
        endpoints : list[str]
            Feed endpoint of each document.
        queries : list[str]
            Extra query of each document.

        Returns
        -------
        list[dict[str, Any]]
            Documents in the order asked for.

        Raises
        ------
        self._site.scrape_error
            If the feed gives no usable document for one of them.
        """
        answers = self._fetch(endpoints, queries)
        documents = [_document(answer) for answer in answers]
        for query, answer, document in zip(queries, answers, documents, strict=True):
            if document is None:
                raise self._site.scrape_error(
                    f"{self._site.name} feed gave no document for {query} (status {answer[0]})"
                )
        return documents

    def _fetch(self, endpoints: list[str], queries: list[str]) -> list[list[Any]]:
        """
        Ask the feed for documents, repeating once those that failed.

        Parameters
        ----------
        endpoints : list[str]
            Feed endpoint of each document.
        queries : list[str]
            Extra query of each document.

        Returns
        -------
        list[list[Any]]
            Status and body of each document, in the order asked for.

        Note
        ----
        A refusal (4xx) is never repeated: access blocks are respected.
        """
        urls = [
            FEED_URL.format(endpoint=endpoint, integration=self._site.integration) + query
            for endpoint, query in zip(endpoints, queries, strict=True)
        ]
        answers = self._ask(urls)
        failed = [i for i, (status, _) in enumerate(answers) if status == 0 or status >= 500]
        if failed:
            self._page.wait_for_timeout(RETRY_PAUSE_MS)
            for index, answer in zip(failed, self._ask([urls[i] for i in failed]), strict=True):
                answers[index] = answer
        return answers

    def _ask(self, urls: list[str]) -> list[list[Any]]:
        """
        Request a list of URLs from inside the page.

        Parameters
        ----------
        urls : list[str]
            Feed URLs.

        Returns
        -------
        list[list[Any]]
            Status and body of each URL, in the same order.
        """
        return self._page.evaluate(_FETCH_SCRIPT, [urls, PARALLEL_REQUESTS, self._timeout_ms])


def detail_event_ids(
    document: dict[str, Any],
    extra_types: frozenset[int] = frozenset(),
) -> Iterator[Any]:
    """
    Choose the events of a list whose match page must be read.

    Parameters
    ----------
    document : dict[str, Any]
        Event-list document of one sport.
    extra_types : frozenset[int]
        Sport types the site needs read besides ``DETAIL_SPORT_TYPES``.

    Returns
    -------
    Iterator[Any]
        Platform ids of the events that may have a result not listed.
    """
    detail_types = DETAIL_SPORT_TYPES | extra_types
    types = {sport["id"]: sport.get("typeId") for sport in document.get("sports") or []}
    results = {market["id"] for market in document.get("markets") or [] if result_market(market)}
    for event in document.get("events") or []:
        listed = results.intersection(event.get("marketIds") or [])
        if not listed or types.get(event.get("sportId")) in detail_types:
            yield event["id"]


def _document(answer: list[Any]) -> dict[str, Any] | None:
    """
    Decode one answer of the feed.

    Parameters
    ----------
    answer : list[Any]
        Status and body of the answer.

    Returns
    -------
    dict[str, Any] | None
        JSON object, or None when the feed gave none.
    """
    status, body = answer
    if status != 200:
        return None
    try:
        document = json.loads(body)
    except json.JSONDecodeError:
        return None
    return document if isinstance(document, dict) else None
