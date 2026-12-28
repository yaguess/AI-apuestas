"""CLI: python -m scrap_providers.providers.versus [options]."""

from __future__ import annotations

from ...auxiliar_functions.versus_cli import build_parser
from ...common_functions.playtech.command import run_site
from .parser import SITE


def main() -> int:
    """
    Run the Versus capture and parse command.

    Returns
    -------
    int
        Zero on success and one when capture or parsing fails.
    """
    return run_site(SITE, build_parser().parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
