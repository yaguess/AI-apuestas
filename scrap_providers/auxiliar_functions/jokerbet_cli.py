"""Command-line argument helpers for the Jokerbet provider."""

from __future__ import annotations

import argparse

from ..common_functions.altenar.command import build_site_parser
from ..providers.jokerbet.parser import SITE


def build_parser() -> argparse.ArgumentParser:
    """
    Build the Jokerbet command-line argument parser.

    Returns
    -------
    argparse.ArgumentParser
        Configured parser for live and offline captures.
    """
    return build_site_parser(SITE)
