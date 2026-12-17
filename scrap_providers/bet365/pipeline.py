"""Shared parse-and-store pipeline used by both capture paths.

Both the live scraper and the offline reader end the same way: turn HTML into
quotes, then append them to storage. Keeping that tail in one place means the
two entry points cannot drift apart.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Callable

from ..models import Quote
from .errors import Bet365ParseError, Bet365Error
from .storage import append_quotes

Parser = Callable[..., list[Quote]]


def parse_and_store(
    html: str,
    *,
    parser: Parser,
    data_dir: Path,
    output_format: str,
    source_url: str,
    captured_at: datetime,
    raw_file: str,
    error_hint: str = "",
) -> tuple[list[Quote], Path]:
    """Parse HTML into quotes and append them to storage.

    Returns the quotes and the path they were written to. Raises
    ``Bet365Error`` when the parser rejects the page.
    """
    try:
        quotes = parser(
            html,
            source_url=source_url,
            captured_at=captured_at,
            raw_file=raw_file,
        )
    except Bet365ParseError as exc:
        suffix = f" {error_hint}" if error_hint else ""
        raise Bet365Error(f"{exc}{suffix}") from exc
    quotes_path = append_quotes(data_dir, quotes, captured_at, output_format)
    return quotes, quotes_path
