"""Provider-parameterized storage for raw captures and normalized quotes.

Providers differ only by their slug: the directory layout, file naming, and
append rules are the same for every provider, so the logic lives here once and
each provider passes its own identifier.
"""

from __future__ import annotations

import csv
import json
from datetime import datetime
from pathlib import Path

from .constants import FORMAT_CSV, FORMAT_JSONL
from .models import Quote

# What: Directory name holding raw provider captures.
# Business rule: Every provider stores its unparsed HTML under the same root so
# offline parsing can find a capture by provider and day.
# Format: Single lowercase path segment.
RAW_DIR_NAME = "raw"

# What: Directory name holding normalized quote files.
# Business rule: Every provider stores its parsed quotes under the same root so
# downstream consumers read one layout for all providers.
# Format: Single lowercase path segment.
QUOTES_DIR_NAME = "quotes"

# What: File extension of a raw provider capture.
# Business rule: Captures are HTML documents, which offline parsing reads back.
# Format: Lowercase extension without the leading dot.
RAW_SUFFIX = "html"

# What: File extension of a raw capture that holds JSON instead of markup.
# Business rule: A provider whose prices arrive as JSON payloads keeps those
# payloads verbatim, so an offline parse replays the provider's own data rather
# than a re-rendered page.
# Format: Lowercase extension without the leading dot.
RAW_SUFFIX_JSON = "json"


def raw_capture_path(
    data_dir: Path,
    provider: str,
    captured_at: datetime,
    raw_suffix: str = RAW_SUFFIX,
) -> Path:
    """
    Build the path a raw capture is stored at.

    Parameters
    ----------
    data_dir : Path
        Root directory for provider captures.
    provider : str
        Provider slug owning the capture.
    captured_at : datetime
        Capture timestamp used for directory and file names.
    raw_suffix : str
        Extension of the raw capture, without the leading dot.

    Returns
    -------
    Path
        Path of the raw capture, including its day directory.
    """
    day = captured_at.date().isoformat()
    timestamp = captured_at.strftime("%H%M%S-%f")[:-3]
    return data_dir / RAW_DIR_NAME / provider / day / f"{timestamp}.{raw_suffix}"


def quote_file_path(
    data_dir: Path,
    provider: str,
    captured_at: datetime,
    output_format: str,
) -> Path:
    """
    Build the path one day of quotes is appended to.

    Parameters
    ----------
    data_dir : Path
        Root directory for provider captures.
    provider : str
        Provider slug owning the quotes.
    captured_at : datetime
        Capture timestamp used for the file name.
    output_format : str
        Supported quote output format.

    Returns
    -------
    Path
        Path of the day's quote file for the provider.
    """
    day = captured_at.date().isoformat()
    return data_dir / QUOTES_DIR_NAME / provider / f"{day}.{output_format}"


def save_raw_html(data_dir: Path, html: str, captured_at: datetime, *, provider: str) -> Path:
    """
    Save a rendered HTML snapshot under the provider capture layout.

    Parameters
    ----------
    data_dir : Path
        Root directory for provider captures.
    html : str
        Rendered HTML to retain.
    captured_at : datetime
        Capture timestamp used for directory and file names.
    provider : str
        Provider slug owning the capture.

    Returns
    -------
    Path
        Path to the saved raw HTML snapshot.
    """
    path = raw_capture_path(data_dir, provider, captured_at)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html, encoding="utf-8")
    return path


def save_raw_json(data_dir: Path, payload: str, captured_at: datetime, *, provider: str) -> Path:
    """
    Save a JSON payload snapshot under the provider capture layout.

    Parameters
    ----------
    data_dir : Path
        Root directory for provider captures.
    payload : str
        JSON text to retain exactly as received.
    captured_at : datetime
        Capture timestamp used for directory and file names.
    provider : str
        Provider slug owning the capture.

    Returns
    -------
    Path
        Path to the saved raw JSON snapshot.
    """
    path = raw_capture_path(data_dir, provider, captured_at, RAW_SUFFIX_JSON)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")
    return path


def append_quotes(
    data_dir: Path,
    quotes: list[Quote],
    captured_at: datetime,
    output_format: str,
    *,
    provider: str,
) -> Path:
    """
    Append normalized quotes to a provider quote file.

    Parameters
    ----------
    data_dir : Path
        Root directory for provider captures.
    quotes : list[Quote]
        Quotes to append.
    captured_at : datetime
        Capture timestamp used for the output file name.
    output_format : str
        Supported quote output format.
    provider : str
        Provider slug owning the quotes.

    Returns
    -------
    Path
        Path to the quote file.

    Raises
    ------
    ValueError
        If the output format is unsupported.

    Note
    ----
    The file is append-only, so a capture never rewrites quotes an earlier run
    already stored.
    """
    path = quote_file_path(data_dir, provider, captured_at, output_format)
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [quote.to_dict() for quote in quotes]
    if output_format == FORMAT_JSONL:
        _append_jsonl(path, records)
    elif output_format == FORMAT_CSV:
        _append_csv(path, records)
    else:
        raise ValueError(f"Unsupported output format: {output_format}")
    return path


def _append_jsonl(path: Path, records: list[dict]) -> None:
    """
    Append one JSON object per line.

    Parameters
    ----------
    path : Path
        Quote file to append to.
    records : list[dict]
        JSON-safe quote records.
    """
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def _append_csv(path: Path, records: list[dict]) -> None:
    """
    Append rows to a CSV quote file, writing the header once.

    Parameters
    ----------
    path : Path
        Quote file to append to.
    records : list[dict]
        JSON-safe quote records, used for the header on a new file.
    """
    write_header = not path.exists() or path.stat().st_size == 0
    with path.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(records[0]))
        if write_header:
            writer.writeheader()
        writer.writerows(records)
