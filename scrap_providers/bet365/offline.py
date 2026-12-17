"""Parse a previously saved rendered Bet365 HTML file without a browser."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from ..models import Quote
from .errors import Bet365Error
from .parser import parse_homepage_markets
from .pipeline import parse_and_store


def parse_html_file(
    *,
    html_file: Path,
    data_dir: Path,
    output_format: str = "jsonl",
    source_url: str,
    captured_at: datetime | None = None,
) -> tuple[list[Quote], Path, Path]:
    """Read, parse, and append quotes from an existing local HTML capture."""
    if not html_file.is_file():
        raise Bet365Error(f"HTML input file does not exist: {html_file}")
    try:
        html = html_file.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise Bet365Error(f"HTML input must be UTF-8: {html_file}") from exc

    timestamp = captured_at or datetime.now(timezone.utc)
    raw_path = html_file.resolve()
    quotes, quotes_path = parse_and_store(
        html,
        parser=parse_homepage_markets,
        data_dir=data_dir,
        output_format=output_format,
        source_url=source_url,
        captured_at=timestamp,
        raw_file=raw_path.as_posix(),
        error_hint=f"Input HTML: {raw_path}",
    )
    return quotes, raw_path, quotes_path
