"""Parse a previously saved rendered Sportium HTML file without a browser."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from ...common_functions.constants import DEFAULT_OUTPUT_FORMAT
from ...common_functions.models import Quote
from .errors import SportiumError
from .parser import parse_and_store, parse_captured_events


def parse_html_file(
    *,
    html_file: Path,
    data_dir: Path,
    source_url: str,
    output_format: str = DEFAULT_OUTPUT_FORMAT,
    captured_at: datetime | None = None,
) -> tuple[list[Quote], Path, Path]:
    """
    Read, parse, and append quotes from an existing local HTML capture.

    Parameters
    ----------
    html_file : Path
        Existing UTF-8 rendered HTML capture.
    data_dir : Path
        Root directory for normalized quote storage.
    source_url : str
        URL recorded in normalized quotes.
    output_format : str
        Quote storage format.
    captured_at : datetime or None
        Capture timestamp; the current UTC time is used when omitted.

    Returns
    -------
    tuple[list[Quote], Path, Path]
        Parsed quotes, resolved input path, and normalized quote path.

    Raises
    ------
    SportiumError
        If the input does not exist or cannot be parsed and stored.
    """
    if not html_file.is_file():
        raise SportiumError(f"HTML input file does not exist: {html_file}")
    try:
        html = html_file.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SportiumError(f"HTML input must be UTF-8: {html_file}") from exc

    timestamp = captured_at or datetime.now(timezone.utc)
    raw_path = html_file.resolve()
    quotes, quotes_path = parse_and_store(
        html,
        parser=parse_captured_events,
        data_dir=data_dir,
        output_format=output_format,
        source_url=source_url,
        captured_at=timestamp,
        raw_file=raw_path.as_posix(),
        error_hint=f"Input HTML: {raw_path}",
    )
    return quotes, raw_path, quotes_path

