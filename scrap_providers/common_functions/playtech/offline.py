"""Parse a saved Playtech capture without a browser."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from ..constants import DEFAULT_OUTPUT_FORMAT
from ..models import Quote
from ..storage import append_quotes
from .parser import parse_capture
from .site import PlaytechSite


def parse_capture_file(
    site: PlaytechSite,
    *,
    html_file: Path,
    data_dir: Path,
    source_url: str,
    output_format: str = DEFAULT_OUTPUT_FORMAT,
    captured_at: datetime | None = None,
) -> tuple[list[Quote], Path, Path]:
    """
    Parse a local capture and store its quotes.

    Parameters
    ----------
    site : PlaytechSite
        Sportsbook the capture belongs to.
    html_file : Path
        Existing UTF-8 JSON capture.
    data_dir : Path
        Root directory for normalized quote storage.
    source_url : str
        URL recorded in the quotes.
    output_format : str
        Quote storage format.
    captured_at : datetime | None
        Timestamp recorded in the quotes; the current UTC time when omitted.

    Returns
    -------
    tuple[list[Quote], Path, Path]
        Parsed quotes, resolved input path, and quote file path.

    Raises
    ------
    site.error
        If the file is missing or unusable.
    """
    if not html_file.is_file():
        raise site.error(f"Capture file does not exist: {html_file}")
    try:
        payload = html_file.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise site.error(f"Capture must be UTF-8: {html_file}") from exc
    raw_path = html_file.resolve()
    timestamp = captured_at or datetime.now(timezone.utc)
    try:
        quotes = parse_capture(
            site,
            payload,
            source_url=source_url,
            captured_at=timestamp,
            raw_file=raw_path.as_posix(),
        )
    except site.parse_error as exc:
        raise site.error(f"{exc} Input capture: {raw_path}") from exc
    quotes_path = append_quotes(
        data_dir, quotes, timestamp, output_format, provider=site.provider
    )
    return quotes, raw_path, quotes_path
