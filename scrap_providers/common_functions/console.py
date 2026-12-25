"""Console setup shared by provider command-line entry points.

Provider data contains names the Windows console code page cannot represent, so
printing a summary would crash the run after its quotes were already stored.
Configuring the stream once keeps every entry point resilient to that.
"""

from __future__ import annotations

import sys

# What: Encoding forced on captured console output.
# Business rule: Provider names are Unicode, and a legacy console code page would
# abort the run while printing them.
# Format: IANA codec name accepted by io.TextIOWrapper.reconfigure.
CONSOLE_ENCODING = "utf-8"

# What: Error policy for characters a console still cannot encode.
# Business rule: An unprintable participant name must degrade to a replacement
# character instead of failing the whole capture.
# Format: Value accepted by io.TextIOWrapper.reconfigure.
CONSOLE_ERRORS = "replace"


def configure_console() -> None:
    """
    Make standard output and standard error survive Unicode provider data.

    Note
    ----
    Streams that cannot be reconfigured, such as one replaced by a test double,
    are left untouched so this stays safe to call unconditionally.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding=CONSOLE_ENCODING, errors=CONSOLE_ERRORS)
        except (ValueError, OSError):
            continue
