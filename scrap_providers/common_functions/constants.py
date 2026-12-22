"""Common constants shared by provider scrapers and storage."""

from __future__ import annotations

# What: Output-format identifier for quote files.
# Use case: Storage and CLI consumers must agree on JSON Lines output.
# Format: Lowercase format name; each file line is one JSON object.
FORMAT_JSONL = "jsonl"

# What: Output-format identifier for quote files.
# Use case: Storage and CLI consumers must agree on CSV output.
# Format: Lowercase format name; the file has one header and one quote per row.
FORMAT_CSV = "csv"

# What: Quote formats accepted by common storage and CLI code.
# Business rule: Keep CLI choices aligned with formats implemented by storage.
# Format: Ordered tuple of lowercase format-name identifiers.
OUTPUT_FORMATS = (FORMAT_JSONL, FORMAT_CSV)

# What: Default quote output format.
# Business rule: Live and offline captures use the same default so entry points do not drift.
# Format: Lowercase format-name identifier equal to one supported format.
DEFAULT_OUTPUT_FORMAT = FORMAT_JSONL
