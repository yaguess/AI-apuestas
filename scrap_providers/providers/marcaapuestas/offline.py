"""Parse a previously saved Marca Apuestas JSON capture without a browser."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from ...common_functions.constants import DEFAULT_OUTPUT_FORMAT
from ...common_functions.models import Quote
from ...common_functions.playtech.offline import parse_capture_file
from .parser import SITE


def parse_html_file(
    *,
    html_file: Path,
    data_dir: Path,
    source_url: str = SITE.page_url,
    output_format: str = DEFAULT_OUTPUT_FORMAT,
    captured_at: datetime | None = None,
) -> tuple[list[Quote], Path, Path]:
    """
    Read, parse, and store quotes from an existing local Marca Apuestas capture.

    Parameters
    ----------
    html_file : Path
        Existing UTF-8 JSON capture.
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

    Note
    ----
    ``MarcaapuestasError`` is raised when the file is missing or unusable.
    """
    return parse_capture_file(
        SITE,
        html_file=html_file,
        data_dir=data_dir,
        source_url=source_url,
        output_format=output_format,
        captured_at=captured_at,
    )
