"""Provider-independent output records."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any


@dataclass(frozen=True, slots=True)
class Quote:
    """
    One observed price for one selection.

    Parameters
    ----------
    provider : str
        Provider identifier.
    sport : str
        Stable sport identifier.
    competition : str
        Competition or event group name.
    event_name : str
        Participant or competitor name.
    home_team : str
        Home participant name.
    away_team : str
        Away participant name.
    event_date_label : str or None
        Provider-provided date label.
    event_time_local : str or None
        Provider-provided local event time.
    market : str
        Normalized market identifier.
    selection : str
        Stable selection identifier.
    selection_name : str
        Display name for the selection.
    odds_decimal : Decimal
        Decimal odds value.
    in_play : bool
        Whether the quote was observed in play.
    source_url : str
        URL from which the quote was captured.
    captured_at : datetime
        UTC capture timestamp.
    raw_file : str
        Relative or absolute path to the source capture.
    event_url : str or None
        Provider page of this match, when the provider publishes a link to it.
    """

    provider: str
    sport: str
    competition: str
    event_name: str
    home_team: str
    away_team: str
    event_date_label: str | None
    event_time_local: str | None
    market: str
    selection: str
    selection_name: str
    odds_decimal: Decimal
    in_play: bool
    source_url: str
    captured_at: datetime
    raw_file: str
    event_url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """
        Convert the quote to a JSON/CSV-safe dictionary.

        Returns
        -------
        dict[str, Any]
            Quote fields with decimal odds and capture timestamps encoded as strings.
        """
        record = asdict(self)
        record["odds_decimal"] = str(self.odds_decimal)
        record["captured_at"] = self.captured_at.isoformat().replace("+00:00", "Z")
        return record
