"""Read-only capture of the public content feed behind Playtech sportsbooks.

A Playtech sportsbook page downloads its whole programme as static, compressed
slices from a public content host, and a small index document names the slices
that make up the current state. Neither needs a session, so the capture reads
them with plain HTTP requests and never opens a browser.

Four kinds of slice build a snapshot, in this order: the base slice (sports,
competitions, and price tables), the full slices, the slices that update the full
ones, and the partial slices published since that update.

Capturing stops at the JSON checkpoint: the slices are written verbatim, encoded
as text, and decoding them is the parser's job.
"""

from __future__ import annotations

import base64
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http import HTTPStatus
from http.client import HTTPException
from pathlib import Path
from typing import Any, Callable, NamedTuple
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from ..constants import DEFAULT_TIMEOUT_MS, USER_AGENT
from ..storage import save_raw_json
from .errors import FeedFormatError, SliceWithdrawn
from .parser import REQUEST_TIME_KEY, SLICES_KEY
from .site import PlaytechSite

# What: Language of the requested slices.
# Business rule: Names must match the Spanish site the quotes describe.
# Format: Lowercase ISO 639-1 code.
FEED_LANGUAGE = "es"

# What: Slice kind holding sports, competitions, and price tables.
# Format: Integer the feed uses in slice names.
BASE_KIND = 8

# What: Slice kind holding the complete programme at one moment.
# Format: Integer the feed uses in slice names.
FULL_KIND = 2

# What: Slice kind holding every change since the complete programme.
# Format: Integer the feed uses in slice names.
UPDATE_KIND = 3

# What: Slice kind holding the changes of a single feed revision.
# Format: Integer the feed uses in slice names.
PARTIAL_KIND = 1

# What: Slices downloaded at the same time.
# Business rule: Project limit on simultaneous requests to one site.
# Units: Count of requests.
FEED_PARALLEL_REQUESTS = 4

# What: Times a snapshot is started before giving up.
# Business rule: The feed replaces its slices continuously, so one named by the
# index can be gone by the time it is requested; a fresh index names new ones.
# Units: Count of attempts.
SNAPSHOT_ATTEMPTS = 3

# What: Milliseconds in one second.
# Use case: The shared timeout is in milliseconds and the HTTP client's is not.
# Units: Milliseconds per second.
MS_PER_SECOND = 1_000


class SliceName(NamedTuple):
    """
    Identity of one slice of the feed.

    Parameters
    ----------
    repository : int
        Feed repository the slice belongs to.
    kind : int
        Slice kind.
    index : int
        Feed revision of the slice.
    partition : int
        Zero-based part number of the slice.
    """

    repository: int
    kind: int
    index: int
    partition: int


def read_index(site: PlaytechSite, timeout_s: float) -> dict[str, Any]:
    """
    Read the document naming the feed's current revisions.

    Parameters
    ----------
    site : PlaytechSite
        Sportsbook being captured.
    timeout_s : float
        Maximum wait in seconds for the request.

    Returns
    -------
    dict[str, Any]
        Feed index document.

    Raises
    ------
    FeedFormatError
        If the index is not a JSON object.
    """
    try:
        index = json.loads(_download(site, f"{site.feed_root}/getmeta", timeout_s))
    except ValueError as exc:
        raise FeedFormatError(f"The feed index is not JSON: {exc}") from exc
    if not isinstance(index, dict):
        raise FeedFormatError("The feed index is not an object")
    return index


def slice_names(index: dict[str, Any]) -> list[SliceName]:
    """
    List the slices that make up the current state of the feed.

    Parameters
    ----------
    index : dict[str, Any]
        Feed index document.

    Returns
    -------
    list[SliceName]
        Slice names in the order they must be applied.

    Raises
    ------
    FeedFormatError
        If the index lacks a revision or part count.
    """
    try:
        repository, full = index["repositoryId"], index["fullIndex"]
        update, latest = index["upd2fullIndex"], index["partialIndex"]
        parts = [(BASE_KIND, index["baseIndex"], 0)]
        parts += [(FULL_KIND, full, part) for part in range(index["fullPartitions"])]
        parts += [(UPDATE_KIND, update, part) for part in range(index["updateToFullPartitions"])]
        parts += [(PARTIAL_KIND, revision, 0) for revision in range(update + 1, latest + 1)]
    except (KeyError, TypeError) as exc:
        raise FeedFormatError(f"The feed index changed shape: {exc!r}") from exc
    return [SliceName(repository, *part) for part in parts]


def download_slices(
    site: PlaytechSite,
    names: list[SliceName],
    timeout_s: float,
) -> list[bytes]:
    """
    Download slices a few at a time.

    Parameters
    ----------
    site : PlaytechSite
        Sportsbook being captured.
    names : list[SliceName]
        Slices to download.
    timeout_s : float
        Maximum wait in seconds for each request.

    Returns
    -------
    list[bytes]
        Compressed slices in the order of their names.
    """
    with ThreadPoolExecutor(FEED_PARALLEL_REQUESTS) as pool:
        return list(pool.map(lambda name: _download(site, _slice_url(site, name), timeout_s), names))


def _slice_url(site: PlaytechSite, name: SliceName) -> str:
    """
    Build the URL of one slice.

    Parameters
    ----------
    site : PlaytechSite
        Sportsbook being captured.
    name : SliceName
        Identity of the slice.

    Returns
    -------
    str
        Absolute URL the sportsbook page itself uses for that slice.
    """
    return (
        f"{site.feed_root}/getslice/{name.repository}_{name.kind}_{FEED_LANGUAGE}"
        f"_{name.index}_{name.partition}.bin"
    )


def _download(site: PlaytechSite, url: str, timeout_s: float) -> bytes:
    """
    Download one public feed document.

    Parameters
    ----------
    site : PlaytechSite
        Sportsbook being captured.
    url : str
        Absolute document URL.
    timeout_s : float
        Maximum wait in seconds for the request.

    Returns
    -------
    bytes
        Response body.

    Raises
    ------
    SliceWithdrawn
        If the document is no longer published.
    site.scrape_error
        If the request is refused or fails.
    """
    request = Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urlopen(request, timeout=timeout_s) as response:
            return response.read()
    except HTTPError as exc:
        if exc.code == HTTPStatus.NOT_FOUND:
            raise SliceWithdrawn(url) from exc
        raise site.scrape_error(f"The feed answered HTTP {exc.code} for {url}") from exc
    except (OSError, HTTPException) as exc:
        raise site.scrape_error(f"Could not read {url}: {exc}") from exc


def capture_snapshot(
    site: PlaytechSite,
    timeout_s: float,
    *,
    read: Callable[[PlaytechSite, float], dict[str, Any]] = read_index,
    download: Callable[[PlaytechSite, list[SliceName], float], list[bytes]] = download_slices,
) -> list[bytes]:
    """
    Download one consistent set of slices, restarting when one is withdrawn.

    Parameters
    ----------
    site : PlaytechSite
        Sportsbook being captured.
    timeout_s : float
        Maximum wait in seconds for each request.
    read : Callable[[PlaytechSite, float], dict[str, Any]]
        Reader of the feed index.
    download : Callable[[PlaytechSite, list[SliceName], float], list[bytes]]
        Downloader of the slices the index names.

    Returns
    -------
    list[bytes]
        Compressed slices in the order they must be applied.

    Raises
    ------
    site.scrape_error
        If every attempt met a withdrawn slice, or a request fails otherwise.
    """
    for _ in range(SNAPSHOT_ATTEMPTS):
        try:
            return download(site, slice_names(read(site, timeout_s)), timeout_s)
        except SliceWithdrawn:
            continue
        except FeedFormatError as exc:
            raise site.scrape_error(str(exc)) from exc
    raise site.scrape_error("The feed kept withdrawing slices during the capture")


def capture_site(
    site: PlaytechSite,
    *,
    data_dir: Path,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str,
) -> tuple[Path, str]:
    """
    Capture the public feed of a site and save the raw payload.

    Parameters
    ----------
    site : PlaytechSite
        Sportsbook to capture.
    data_dir : Path
        Root directory for raw captures.
    timeout_ms : int
        Maximum wait in milliseconds for each request.
    url : str
        Sportsbook URL recorded as the source of the quotes.

    Returns
    -------
    tuple[Path, str]
        Saved raw payload path and the source URL.

    Note
    ----
    ``site.scrape_error`` is raised when the feed refuses a request or cannot be
    read as one snapshot.
    """
    captured_at = datetime.now(timezone.utc)
    slices = capture_snapshot(site, timeout_ms / MS_PER_SECOND)
    return save_snapshot(site, slices, data_dir=data_dir, captured_at=captured_at), url


def save_snapshot(
    site: PlaytechSite,
    slices: list[bytes],
    *,
    data_dir: Path,
    captured_at: datetime,
) -> Path:
    """
    Save the slices of one snapshot as a raw JSON capture.

    Parameters
    ----------
    site : PlaytechSite
        Sportsbook the slices belong to.
    slices : list[bytes]
        Compressed slices in the order they must be applied.
    data_dir : Path
        Root directory for raw captures.
    captured_at : datetime
        Moment the slices were requested.

    Returns
    -------
    Path
        Saved raw payload path.
    """
    payload = json.dumps(
        {
            REQUEST_TIME_KEY: captured_at.isoformat(),
            SLICES_KEY: [base64.b64encode(content).decode("ascii") for content in slices],
        }
    )
    return save_raw_json(data_dir, payload, captured_at, provider=site.provider)
