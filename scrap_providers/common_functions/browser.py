"""Browser settings shared by provider scrapers."""

from __future__ import annotations

# What: Command-line switches that keep a browser from loading images.
# Business rule: Captures read text and prices only. Unlike request blocking,
# this keeps the browser cache on, so walks that reload the same application on
# every page stay fast.
# Format: Tuple of Chromium switches.
IMAGE_FREE_ARGUMENTS = ("--blink-settings=imagesEnabled=false",)
