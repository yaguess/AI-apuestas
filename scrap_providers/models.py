"""Provider-independent output records."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any


@dataclass(frozen=True, slots=True)
class Quote:
    """One observed price for one selection; timestamps are UTC ISO 8601."""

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

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON/CSV-safe dictionary without losing decimal precision."""
        record = asdict(self)
        record["odds_decimal"] = str(self.odds_decimal)
        record["captured_at"] = self.captured_at.isoformat().replace("+00:00", "Z")
        return record
