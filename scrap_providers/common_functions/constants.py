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

# Common constants
# What: Market identifier for a three-way result market.
# Business rule: Every provider exposing home, draw, and away prices normalizes to
# this slug so the same market is comparable across providers.
# Format: Stable uppercase market identifier.
MARKET_1X2 = "1X2"

# What: Market identifier for a two-way result market.
# Business rule: Every provider exposing exactly two outcomes normalizes to this
# slug so the same market is comparable across providers.
# Format: Stable lowercase market identifier.
MARKET_MONEYLINE = "moneyline"

# What: Selection mapping for three-way result prices.
# Business rule: Fixes the identifiers and order every provider must emit for the
# three-way result market, so a draw is always the middle selection.
# Format: Ordered tuples of (selection identifier, provider label).
SELECTIONS_1X2 = (("home", "1"), ("draw", "X"), ("away", "2"))

# What: Selection mapping for two-way result prices.
# Business rule: Fixes the identifiers and order every provider must emit for the
# two-way result market.
# Format: Ordered tuples of (selection identifier, provider label).
SELECTIONS_2WAY = (("home", "1"), ("away", "2"))

# What: Browser user-agent string for live captures.
# Business rule: Every provider presents the same desktop Chrome identity.
# Format: Mozilla-compatible HTTP User-Agent string.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# What: Default live-capture timeout.
# Business rule: Navigation and DOM waits use the same budget in every provider.
# Units: Milliseconds.
DEFAULT_TIMEOUT_MS = 45_000

# What: CSS selector for the link from an event row to its match page.
# Business rule: Alerts link straight to the match so a bet is placed quickly.
# Format: CSS type-and-attribute selector.
ROW_LINK_SELECTOR = "a[href]"
