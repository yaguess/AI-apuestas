"""Command-line argument helpers for the Marca Apuestas provider."""

from __future__ import annotations

import argparse

from ..common_functions.playtech.command import build_site_parser
from ..providers.marcaapuestas.parser import SITE


def build_parser() -> argparse.ArgumentParser:
    """
    Build the Marca Apuestas command-line argument parser.

    Returns
    -------
    argparse.ArgumentParser
        Configured parser for live and offline captures.
    """
    return build_site_parser(SITE)
