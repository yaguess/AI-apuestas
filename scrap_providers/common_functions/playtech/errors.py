"""Errors of the Playtech feed, translated to each provider's own at its edges."""

from __future__ import annotations


class FeedFormatError(ValueError):
    """The feed does not follow the known format."""


class SliceWithdrawn(Exception):
    """A slice named by the index is no longer published."""
