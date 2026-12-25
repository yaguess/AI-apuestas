"""Provider-specific storage entry points for William Hill captures.

The layout, file naming, and append rules are shared with every other provider;
this module only binds them to the William Hill provider slug.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from ...common_functions.models import Quote
from ...common_functions.storage import append_quotes as append_common_quotes
from ...common_functions.storage import save_raw_json as save_common_raw_json

# What: Provider identifier for William Hill captures and quotes.
# Business rule: Raw captures and normalized quotes are filed under this slug.
# Format: Stable lowercase provider identifier.
PROVIDER = "williamhill"


def save_raw_json(data_dir: Path, payload: str, captured_at: datetime) -> Path:
    """
    Save a William Hill JSON payload under the provider capture layout.

    Parameters
    ----------
    data_dir : Path
        Root directory for provider captures.
    payload : str
        JSON text to retain exactly as received.
    captured_at : datetime
        Capture timestamp used for directory and file names.

    Returns
    -------
    Path
        Path to the saved raw JSON snapshot.
    """
    return save_common_raw_json(data_dir, payload, captured_at, provider=PROVIDER)


def append_quotes(
    data_dir: Path,
    quotes: list[Quote],
    captured_at: datetime,
    output_format: str,
) -> Path:
    """
    Append normalized William Hill quotes to the provider quote file.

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

    Returns
    -------
    Path
        Path to the quote file.

    Raises
    ------
    ValueError
        If the output format is unsupported.
    """
    return append_common_quotes(
        data_dir,
        quotes,
        captured_at,
        output_format,
        provider=PROVIDER,
    )

