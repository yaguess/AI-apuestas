"""Command-line argument helpers for the AdmiralBet provider."""

from __future__ import annotations

import argparse

from ..common_functions.altenar.command import build_site_parser
from ..providers.admiralbet.parser import SITE


def build_parser() -> argparse.ArgumentParser:
    """
    Build the AdmiralBet command-line argument parser.

    Returns
    -------
    argparse.ArgumentParser
        Configured parser for live and offline captures.
    """
    return build_site_parser(SITE)
