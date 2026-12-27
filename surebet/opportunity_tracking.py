"""
Persist the lifetime of arbitrage opportunities across monitoring cycles.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Collection, Iterable


def opportunity_id(opportunity: dict) -> str:
    """
    Build a stable identifier for an arbitrage opportunity.

    Parameters
    ----------
    opportunity : dict
        JSON-safe opportunity record.

    Returns
    -------
    str
        Stable identifier for the event and market.
    """
    identity = (
        opportunity["sport"],
        opportunity["home"],
        opportunity["away"],
        opportunity["market"],
    )
    payload = json.dumps(identity, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def load_tracking(path: Path) -> dict:
    """
    Load active opportunities and closed incidents.

    Parameters
    ----------
    path : Path
        Tracking JSON file.

    Returns
    -------
    dict
        Tracking state.
    """
    if not path.is_file():
        return {"active": {}, "incidents": []}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"active": {}, "incidents": []}


def save_tracking(path: Path, state: dict) -> None:
    """
    Persist active opportunities and closed incidents.

    Parameters
    ----------
    path : Path
        Tracking JSON file.
    state : dict
        Tracking state.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def utc_now() -> str:
    """
    Build one UTC ISO timestamp.

    Returns
    -------
    str
        UTC timestamp.
    """
    return datetime.now(timezone.utc).isoformat()


def close_opportunity(state: dict, identifier: str, ended_at: str) -> None:
    """
    Close one active opportunity and add an incident.

    Parameters
    ----------
    state : dict
        Tracking state.
    identifier : str
        Active opportunity identifier.
    ended_at : str
        UTC end timestamp.
    """
    active = state["active"].pop(identifier)
    started = datetime.fromisoformat(active["first_seen"])
    ended = datetime.fromisoformat(ended_at)
    state["incidents"].append(
        {
            "id": identifier,
            "opportunity": active["opportunity"],
            "first_seen": active["first_seen"],
            "last_seen": active["last_seen"],
            "ended_at": ended_at,
            "duration_minutes": round((ended - started).total_seconds() / 60, 2),
        }
    )


def update_tracking(
    path: Path,
    opportunities: Iterable[dict],
    *,
    allowed_ids: set[str] | None = None,
    keep_ids: Collection[str] = (),
) -> dict:
    """
    Update tracking for a monitoring scan.

    Parameters
    ----------
    path : Path
        Tracking JSON file.
    opportunities : Iterable[dict]
        Opportunities observed in this scan.
    allowed_ids : set[str] or None
        Existing opportunity identifiers allowed to be tracked.
    keep_ids : Collection[str]
        Identifiers left active and unchanged when not observed, because their
        providers could not be checked.

    Returns
    -------
    dict
        Updated tracking state.
    """
    state = load_tracking(path)
    state.setdefault("active", {})
    state.setdefault("incidents", [])
    observed = {opportunity_id(item): item for item in opportunities}
    if allowed_ids is not None:
        observed = filter_observed(observed, allowed_ids)
    now = utc_now()
    close_missing(state, {*observed, *keep_ids}, now)
    refresh_observed(state, observed, now)
    save_tracking(path, state)
    return state


def filter_observed(observed: dict, allowed_ids: set[str]) -> dict:
    """
    Keep only allowed observed opportunities.

    Parameters
    ----------
    observed : dict
        Observed opportunities by identifier.
    allowed_ids : set[str]
        Allowed identifiers.

    Returns
    -------
    dict
        Filtered observations.
    """
    return {
        identifier: item
        for identifier, item in observed.items()
        if identifier in allowed_ids
    }


def close_missing(state: dict, open_ids: Collection[str], now: str) -> None:
    """
    Close active opportunities that are no longer open.

    Parameters
    ----------
    state : dict
        Tracking state.
    open_ids : Collection[str]
        Identifiers that stay active.
    now : str
        UTC timestamp for closure.
    """
    for identifier in list(state["active"]):
        if identifier not in open_ids:
            close_opportunity(state, identifier, now)


def refresh_observed(state: dict, observed: dict, now: str) -> None:
    """
    Add or refresh observed opportunities.

    Parameters
    ----------
    state : dict
        Tracking state.
    observed : dict
        Observed opportunities by identifier.
    now : str
        UTC timestamp for refresh.
    """
    for identifier, opportunity in observed.items():
        if identifier in state["active"]:
            state["active"][identifier]["last_seen"] = now
            state["active"][identifier]["opportunity"] = opportunity
        else:
            state["active"][identifier] = {
                "first_seen": now,
                "last_seen": now,
                "opportunity": opportunity,
            }


def close_active(path: Path) -> dict:
    """
    Close every active opportunity when monitoring stops.

    Parameters
    ----------
    path : Path
        Tracking JSON file.

    Returns
    -------
    dict
        Updated tracking state.
    """
    state = load_tracking(path)
    now = utc_now()
    for identifier in list(state["active"]):
        close_opportunity(state, identifier, now)
    save_tracking(path, state)
    return state
