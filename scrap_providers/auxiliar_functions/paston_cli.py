"""Command-line argument helpers for the Pastón provider."""

from __future__ import annotations

import argparse

from ..common_functions.altenar.command import build_site_parser
from ..providers.paston.parser import SITE


def build_parser() -> argparse.ArgumentParser:
    """
    Build the Pastón command-line argument parser.

    Returns
    -------
    argparse.ArgumentParser
        Configured parser for live and offline captures.
    """
    return build_site_parser(SITE)
