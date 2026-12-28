"""Read-only capture of Versus's public content feed."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from ...common_functions.constants import DEFAULT_TIMEOUT_MS
from ...common_functions.playtech.errors import SliceWithdrawn as _SliceWithdrawn  # noqa: F401
from ...common_functions.playtech.feed import MS_PER_SECOND, capture_snapshot, save_snapshot
from ...common_functions.playtech.feed import download_slices as _download_slices
from ...common_functions.playtech.feed import read_index as _read_index
from ...common_functions.playtech.feed import slice_names as _slice_names  # noqa: F401
from .parser import SITE

# What: Versus public sportsbook page.
# Use case: Source URL recorded in every quote.
# Format: Absolute HTTPS URL.
DEFAULT_URL = SITE.page_url


def scrape_versus(
    *,
    data_dir: Path,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str = DEFAULT_URL,
) -> tuple[Path, str]:
    """
    Capture public Versus events and save the raw payload.

    Parameters
    ----------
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
    ``VersusScrapeError`` is raised when the feed refuses a request.
    """
    captured_at = datetime.now(timezone.utc)
    slices = _capture_snapshot(timeout_ms / MS_PER_SECOND)
    return save_snapshot(SITE, slices, data_dir=data_dir, captured_at=captured_at), url


def _capture_snapshot(timeout_s: float) -> list[bytes]:
    """
    Download one consistent set of slices of the Versus feed.

    Parameters
    ----------
    timeout_s : float
        Maximum wait in seconds for each request.

    Returns
    -------
    list[bytes]
        Compressed slices in the order they must be applied.
    """
    return capture_snapshot(SITE, timeout_s, read=_read_index, download=_download_slices)
