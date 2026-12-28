"""Read-only capture of DAZN Bet's public pre-match result markets.

The public site embeds its sportsbook from a second DAZN Bet host. That
application prints no prices in its markup: it subscribes to small JSON documents
over the sportsbook's own public WebSocket service, one document per sport count,
event list, event, and market, without any login.

The capture opens the sportsbook application in Chromium and, from inside that
page, subscribes to the same documents the application itself uses:

1. The event counts, naming every sport with upcoming events.
2. The upcoming-event list of each sport in scope. The service cuts a list at 500
   events, so a sport whose list is shorter than its count is read again one
   competition at a time.
3. Each event, naming its participants, kickoff, and result markets.
4. The competitions and result markets those events name.

Each subscription is cancelled as soon as its document arrives. Capturing stops at
the JSON checkpoint; parsing plus storage are a later step that reads the file
this module returns.
"""

from __future__ import annotations

import base64
import binascii
import gzip
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, sync_playwright

from ...common_functions.browser import IMAGE_FREE_ARGUMENTS
from ...common_functions.constants import DEFAULT_TIMEOUT_MS, USER_AGENT
from ...common_functions.sports import is_sport_of_interest
from .errors import DaznbetError
from .parser import (
    CAPTURED_AT_KEY,
    COMPETITIONS_SECTION,
    EVENTS_SECTION,
    MARKETS_SECTION,
    resolve_sport,
)
from .storage import save_raw_json

# What: DAZN Bet public sportsbook page.
# Use case: Recorded as the source of every quote and used to build match links.
# Format: Absolute HTTPS URL.
DEFAULT_URL = "https://www.daznbet.es/es-es/deportes"

# What: Sportsbook application the public page embeds.
# Business rule: The document service belongs to this host, so the capture opens
# the application itself, without the casino shell around it.
# Format: Absolute HTTPS URL.
SPORTSBOOK_URL = "https://sb-pp-esfe.daznbet.es/"

# What: Origin of the sportsbook's document service.
# Business rule: Only the site's own public service is read.
# Format: Absolute WSS origin without a trailing slash.
SERVICE_ORIGIN = "wss://sb-pp-esfe.daznbet.es"

# What: Service that publishes each kind of document.
# Business rule: A destination asked of another service is refused as unknown.
# Format: First path segment of the service URL.
EVENT_SERVICE = "eventlivedocl1"
EVENT_LIST_SERVICE = "eventmaplivedocl1"
MARKET_SERVICE = "marketlivedocl1"

# What: Destinations of the documents the capture reads.
# Business rule: These are the destinations the application itself subscribes to;
# the ones ending in a separator take a sport code or document identifier.
# Format: Service destination names.
SPORT_COUNTS_DESTINATION = "eventcounts/sport"
COMPETITION_COUNTS_DESTINATION = "competitioncount/sport"
UPCOMING_DESTINATION = "eventmap/upcoming"
EVENT_DESTINATION = "events/"
COMPETITION_DESTINATION = "competitions/"
MARKET_DESTINATION = "markets/"

# What: Subscription headers narrowing a document.
# Business rule: The application sends them to count or list one sport's
# competitions, which is how a list cut at its size limit is completed.
# Format: Service header names.
SPORT_HEADER = "X-SportIds"
COMPETITION_HEADER = "X-CompetitionID"

# What: Event slots holding full-match result markets.
# Business rule: Each event names its main markets by slot, so only these markets
# are requested instead of the hundreds an event offers. The parser still checks
# what each one is, because a slot's meaning varies by sport.
# Format: Tuple of provider slot codes.
RESULT_SLOTS = ("MAIN", "WIN", "WIN2", "WIN+SO", "MO1+LI1", "MT+BT", "WIN+2D")

# What: Documents awaited at the same time.
# Business rule: Keeps the load on the site at the level of an ordinary page.
# Units: Count of subscriptions.
PARALLEL_REQUESTS = 4

# What: Longest wait for one document or connection.
# Business rule: Documents normally arrive within a fraction of a second.
# Units: Milliseconds.
DOCUMENT_TIMEOUT_MS = 8_000

# What: Rounds in which unanswered documents are requested.
# Business rule: One repeat covers a dropped connection without insisting.
# Units: Count of rounds.
REQUEST_ROUNDS = 2

# What: Largest share of documents that may stay unanswered.
# Business rule: Beyond this the capture would silently miss matches, so it fails.
# Units: Fraction of the requested documents.
MAX_MISSING_SHARE = 0.02

# What: Locale and timezone asked of the captured browser.
# Business rule: Names must match the Spanish market the quotes describe.
# Format: Dict of Playwright browser-context options.
CAPTURE_CONTEXT_SETTINGS = {"locale": "es-ES", "timezone_id": "Europe/Madrid"}

# What: Script reading a list of documents from the service.
# Business rule: Speaks the same protocol as the application: STOMP frames in a
# SockJS envelope, one connection per service.
# Format: JavaScript source evaluated with the service origin, the requests as
# [service, destination, headers], the parallel limit, and the timeout; answers
# keep the order of the requests and are null when no document arrived.
_DOCUMENTS_SCRIPT = r"""
async ([origin, requests, parallel, timeout]) => {
  const connections = {};
  const connect = (service) => new Promise((resolve, reject) => {
    const server = String(Math.floor(Math.random() * 1000)).padStart(3, '0');
    const session = Math.random().toString(36).slice(2, 10).padEnd(8, '0');
    const socket = new WebSocket(`${origin}/${service}/livedoc/${server}/${session}/websocket`);
    const waiting = new Map();
    let counter = 0;
    const send = (command, headers) => {
      if (socket.readyState !== WebSocket.OPEN) return;
      const lines = Object.entries(headers).map(([name, value]) => `${name}:${value}\n`);
      socket.send(JSON.stringify([`${command}\n${lines.join('')}\n\0`]));
    };
    const drop = () => {
      delete connections[service];
      reject(new Error('closed'));
      for (const finish of [...waiting.values()]) finish(null);
      socket.close();
    };
    const read = (destination, headers) => new Promise((done) => {
      const id = `sub-${counter++}`;
      const timer = setTimeout(() => waiting.get(id)?.(null), timeout);
      waiting.set(id, (answer) => {
        clearTimeout(timer);
        waiting.delete(id);
        send('UNSUBSCRIBE', { id });
        done(answer);
      });
      send('SUBSCRIBE', {
        ...headers, 'X-Lang': 'es', sendEmpty: 'true',
        'content-type': 'application/octet-stream', id, destination,
      });
    });
    const receive = (frame) => {
      const split = frame.indexOf('\n\n');
      const [command, ...lines] = frame.slice(0, split).split('\n');
      const headers = Object.fromEntries(lines.map((line) => {
        const colon = line.indexOf(':');
        return [line.slice(0, colon), line.slice(colon + 1)];
      }));
      if (command === 'CONNECTED') resolve({ read, close: () => socket.close() });
      if (command === 'ERROR') drop();
      if (command === 'MESSAGE') {
        waiting.get(headers.subscription)?.({
          compressed: headers['is-compressed'] === 'true',
          body: frame.slice(split + 2).replace(/\0$/, ''),
        });
      }
    };
    socket.onerror = drop;
    socket.onclose = drop;
    socket.onmessage = ({ data }) => {
      if (data === 'o') send('CONNECT', { 'accept-version': '1.1,1.0', 'heart-beat': '10000,10000' });
      if (data[0] === 'a') JSON.parse(data.slice(1)).forEach(receive);
    };
    setTimeout(() => reject(new Error('timeout')), timeout);
  });
  const answers = new Array(requests.length).fill(null);
  let next = 0;
  const worker = async () => {
    while (next < requests.length) {
      const index = next++;
      const [service, destination, headers] = requests[index];
      try {
        connections[service] ??= connect(service);
        answers[index] = await (await connections[service]).read(destination, headers);
      } catch (error) {
        delete connections[service];
      }
    }
  };
  await Promise.all(Array.from({ length: parallel }, worker));
  for (const connection of Object.values(connections)) {
    connection.then((open) => open.close()).catch(() => {});
  }
  return answers;
}
"""

Request = tuple[str, str, dict[str, str]]


class DaznbetScrapeError(DaznbetError):
    """A live capture failed or returned no trustworthy payload."""


def scrape_daznbet(
    *,
    data_dir: Path,
    headless: bool = True,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str = DEFAULT_URL,
) -> tuple[Path, str]:
    """
    Capture public DAZN Bet result documents and save the raw payload.

    Parameters
    ----------
    data_dir : Path
        Root directory for raw captures.
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation.
    url : str
        Public page recorded as the source of the capture.

    Returns
    -------
    tuple[Path, str]
        Saved raw payload path and the source URL.

    Raises
    ------
    DaznbetScrapeError
        If the sportsbook cannot be opened or its documents cannot be read.
    """
    captured_at = datetime.now(timezone.utc)
    payload = _capture_payload(headless=headless, timeout_ms=timeout_ms)
    return save_raw_json(data_dir, payload, captured_at), url


def _capture_payload(*, headless: bool, timeout_ms: int) -> str:
    """
    Open the sportsbook application and read its documents.

    Parameters
    ----------
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation.

    Returns
    -------
    str
        JSON payload holding the captured documents.

    Raises
    ------
    DaznbetScrapeError
        If the sportsbook cannot be opened or its documents cannot be read.
    """
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless, args=IMAGE_FREE_ARGUMENTS)
        try:
            context = browser.new_context(user_agent=USER_AGENT, **CAPTURE_CONTEXT_SETTINGS)
            page = context.new_page()
            _open_sportsbook(page, timeout_ms)
            return json.dumps(_capture_documents(page), ensure_ascii=False)
        except PlaywrightError as exc:
            raise DaznbetScrapeError(f"DAZN Bet capture failed: {exc}") from exc
        finally:
            browser.close()


def _open_sportsbook(page: Page, timeout_ms: int) -> None:
    """
    Open the sportsbook application.

    Parameters
    ----------
    page : Page
        Page the capture drives.
    timeout_ms : int
        Maximum wait in milliseconds for navigation.

    Raises
    ------
    DaznbetScrapeError
        If the site refuses the page.
    """
    response = page.goto(SPORTSBOOK_URL, wait_until="domcontentloaded", timeout=timeout_ms)
    if response is None or not response.ok:
        status = response.status if response else "no response"
        raise DaznbetScrapeError(f"DAZN Bet refused the sportsbook page: {status}")


def _capture_documents(page: Page) -> dict[str, Any]:
    """
    Read every document the parser needs.

    Parameters
    ----------
    page : Page
        Page holding the sportsbook application.

    Returns
    -------
    dict[str, Any]
        Capture time and the competition, event, and market documents.

    Raises
    ------
    DaznbetScrapeError
        If too many documents stay unanswered or no event is listed.
    """
    event_ids = _upcoming_event_ids(page)
    if not event_ids:
        raise DaznbetScrapeError("The sportsbook lists no upcoming event in scope")
    events = _documents_by_id(page, EVENT_SERVICE, EVENT_DESTINATION, event_ids)
    competitions = _documents_by_id(
        page, EVENT_SERVICE, COMPETITION_DESTINATION, _competition_ids(events)
    )
    markets = _documents_by_id(page, MARKET_SERVICE, MARKET_DESTINATION, _market_ids(events))
    return {
        CAPTURED_AT_KEY: datetime.now(timezone.utc).isoformat(),
        COMPETITIONS_SECTION: competitions,
        EVENTS_SECTION: events,
        MARKETS_SECTION: markets,
    }


def _upcoming_event_ids(page: Page) -> list[str]:
    """
    List the upcoming events of every sport in scope.

    Parameters
    ----------
    page : Page
        Page holding the sportsbook application.

    Returns
    -------
    list[str]
        Provider event identifiers without repeats.

    Raises
    ------
    DaznbetScrapeError
        If the counts or lists cannot be read.
    """
    counts = _sport_counts(page)
    codes = list(counts)
    lists = _read_documents(
        page, [(EVENT_LIST_SERVICE, f"{UPCOMING_DESTINATION}{code}", {}) for code in codes]
    )
    event_ids: list[str] = []
    for code, document in zip(codes, lists, strict=True):
        found = _listed_ids(document)
        if len(found) < counts[code]:
            found = list(dict.fromkeys(found + _competition_event_ids(page, code)))
        _report_shortfall(code, len(found), counts[code])
        event_ids.extend(found)
    return list(dict.fromkeys(event_ids))


def _sport_counts(page: Page) -> dict[str, int]:
    """
    Read how many upcoming events the site counts per sport in scope.

    Parameters
    ----------
    page : Page
        Page holding the sportsbook application.

    Returns
    -------
    dict[str, int]
        Upcoming event count by provider sport code.

    Raises
    ------
    DaznbetScrapeError
        If the counts cannot be read.
    """
    document = _read_documents(page, [(EVENT_SERVICE, SPORT_COUNTS_DESTINATION, {})])[0]
    per_sport = (document or {}).get("perSport") or {}
    return {
        code: count["totalUpcoming"]
        for code, count in per_sport.items()
        if count.get("totalUpcoming") and is_sport_of_interest(resolve_sport(code))
    }


def _competition_event_ids(page: Page, sport_code: str) -> list[str]:
    """
    List the upcoming events of one sport competition by competition.

    Parameters
    ----------
    page : Page
        Page holding the sportsbook application.
    sport_code : str
        Provider sport code.

    Returns
    -------
    list[str]
        Provider event identifiers of every competition with upcoming events.

    Raises
    ------
    DaznbetScrapeError
        If the competition counts or lists cannot be read.
    """
    request = (EVENT_SERVICE, COMPETITION_COUNTS_DESTINATION, {SPORT_HEADER: sport_code})
    document = _read_documents(page, [request])[0] or {}
    sport = (document.get("perSport") or {}).get(sport_code) or {}
    requests = [
        (EVENT_LIST_SERVICE, f"{UPCOMING_DESTINATION}{sport_code}", {COMPETITION_HEADER: key})
        for key, count in (sport.get("perCompetition") or {}).items()
        if count.get("totalUpcoming")
    ]
    lists = _read_documents(page, requests)
    return [event_id for listed in lists for event_id in _listed_ids(listed)]


def _listed_ids(document: dict[str, Any] | None) -> list[str]:
    """
    Read the event identifiers of one event list.

    Parameters
    ----------
    document : dict[str, Any] or None
        Event-list document, if it arrived.

    Returns
    -------
    list[str]
        Provider event identifiers in list order.
    """
    return list((document or {}).get("events") or {})


def _report_shortfall(sport_code: str, found: int, counted: int) -> None:
    """
    Warn when fewer events are listed than the site counts.

    Parameters
    ----------
    sport_code : str
        Provider sport code.
    found : int
        Events listed for the sport.
    counted : int
        Upcoming events the site counts for the sport.

    Note
    ----
    Events start while the capture runs, so a difference of a few is normal.
    """
    if found < counted:
        print(f"WARNING: {sport_code}: listed {found} of {counted} events", file=sys.stderr)


def _competition_ids(events: dict[str, Any]) -> list[str]:
    """
    Read the competitions the captured events belong to.

    Parameters
    ----------
    events : dict[str, Any]
        Event documents by identifier.

    Returns
    -------
    list[str]
        Provider competition identifiers without repeats.
    """
    found = (event.get("competitionId") for event in events.values())
    return list(dict.fromkeys(key for key in found if key))


def _market_ids(events: dict[str, Any]) -> list[str]:
    """
    Read the markets the captured events name in their result slots.

    Parameters
    ----------
    events : dict[str, Any]
        Event documents by identifier.

    Returns
    -------
    list[str]
        Provider market identifiers without repeats.
    """
    found: dict[str, None] = {}
    for event in events.values():
        slots = event.get("miniCoupons") or {}
        for slot in RESULT_SLOTS:
            found.update(dict.fromkeys(key for key in slots.get(slot) or [] if key))
    return list(found)


def _documents_by_id(
    page: Page,
    service: str,
    destination: str,
    identifiers: list[str],
) -> dict[str, Any]:
    """
    Read one document per identifier.

    Parameters
    ----------
    page : Page
        Page holding the sportsbook application.
    service : str
        Service publishing the documents.
    destination : str
        Destination prefix the identifiers complete.
    identifiers : list[str]
        Provider document identifiers.

    Returns
    -------
    dict[str, Any]
        Documents by identifier, without the ones the site has withdrawn.

    Raises
    ------
    DaznbetScrapeError
        If too many documents stay unanswered.
    """
    requests = [(service, f"{destination}{identifier}", {}) for identifier in identifiers]
    documents = _read_documents(page, requests)
    return {
        identifier: document
        for identifier, document in zip(identifiers, documents, strict=True)
        if document
    }


def _read_documents(page: Page, requests: list[Request]) -> list[dict[str, Any] | None]:
    """
    Read documents from the service, repeating unanswered requests.

    Parameters
    ----------
    page : Page
        Page holding the sportsbook application.
    requests : list[Request]
        Service, destination, and headers of each document.

    Returns
    -------
    list[dict[str, Any] | None]
        Documents in request order, None for the few that never arrived.

    Raises
    ------
    DaznbetScrapeError
        If more documents than tolerated stay unanswered.
    """
    documents: list[dict[str, Any] | None] = [None] * len(requests)
    pending = list(range(len(requests)))
    for _ in range(REQUEST_ROUNDS):
        if not pending:
            break
        answers = page.evaluate(
            _DOCUMENTS_SCRIPT,
            [
                SERVICE_ORIGIN,
                [requests[index] for index in pending],
                PARALLEL_REQUESTS,
                DOCUMENT_TIMEOUT_MS,
            ],
        )
        for index, answer in zip(pending, answers, strict=True):
            documents[index] = _document_of(answer)
        pending = [index for index in pending if documents[index] is None]
    if len(pending) > len(requests) * MAX_MISSING_SHARE:
        raise DaznbetScrapeError(
            f"{len(pending)} of {len(requests)} documents never arrived, "
            f"for example {requests[pending[0]][1]}"
        )
    return documents


def _document_of(answer: dict[str, Any] | None) -> dict[str, Any] | None:
    """
    Read one service answer into the document it holds.

    Parameters
    ----------
    answer : dict[str, Any] or None
        Body of the answer and whether it is compressed, if one arrived.

    Returns
    -------
    dict[str, Any] or None
        The document, empty when the site has none, or None when the answer is
        missing or unreadable.

    Note
    ----
    The first answer to a subscription is a JSON patch whose only operation adds
    the whole document; an empty object means that nothing is published.
    """
    if answer is None:
        return None
    try:
        body = answer["body"]
        if answer["compressed"]:
            body = gzip.decompress(base64.b64decode(body)).decode("utf-8")
        patch = json.loads(body)
    except (ValueError, OSError, EOFError, binascii.Error):
        return None
    if not patch:
        return {}
    document = patch[0].get("value") if isinstance(patch, list) else None
    return document if isinstance(document, dict) else None
