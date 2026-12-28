"""
Listen for Telegram commands and recheck tracked opportunities on request.

Usage
-----
    python telegram_bot.py
"""

from __future__ import annotations

import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from run_all import (
    DEFAULT_PARALLEL,
    filtered_candidates,
    opportunity_providers,
    provider_names,
    run_capture_stage,
)
from scrap_providers.common_functions.run_lock import RunInProgressError, run_lock
from scrap_providers.common_functions.telegram import (
    TelegramConfig,
    TelegramError,
    call_api,
    load_config,
    send_blocks,
)
from surebet.alert_message import build_check_summary
from surebet.find_arbitrage import (
    capture_timestamp,
    find_opportunities,
    json_opportunity,
    latest_quotes,
)
from surebet.opportunity_tracking import load_tracking, opportunity_id, update_tracking

# What: Capture root and tracking file used by the bot.
# Business rule: These match the run_all.py defaults so a check follows up on the
# opportunities the latest run reported.
# Format: Absolute paths.
DATA_DIR = Path(__file__).resolve().parent / "scrap_providers" / "data"
TRACKING_FILE = DATA_DIR / "opportunity_tracking.json"

# What: Command that rechecks the tracked opportunities.
# Use case: Typed, or picked from the bot's menu, on the phone.
# Format: Lowercase command name without the leading slash.
CHECK_COMMAND = "check"

# What: Reply to anything that is not a known command.
# Use case: Reminds the user what the bot can do.
# Format: Plain text.
HELP_TEXT = f"Send /{CHECK_COMMAND} to see which opportunities are still available."

# What: Longest time one update request stays open waiting for a message.
# Business rule: Long polling answers at once without calling Telegram constantly.
# Format: Seconds.
POLL_SECONDS = 50

# What: Pause after a failed update request.
# Business rule: Ride out connection drops without hammering Telegram.
# Format: Seconds.
RETRY_SECONDS = 10

# What: Age above which commands waiting at startup are ignored.
# Business rule: A request sent hours ago, while the computer was off, must not
# start a scrape when the bot comes back.
# Format: Seconds.
MAX_COMMAND_AGE_SECONDS = 300


class CheckResult(NamedTuple):
    """
    Hold the outcome of rechecking the tracked opportunities.
    """

    available: list[dict]
    gone: list[dict]
    unverified: list[dict]


def fresh_opportunities(data_dir: Path, since: datetime) -> dict[str, dict]:
    """
    Find in-range opportunities using only recently captured odds.

    Parameters
    ----------
    data_dir : Path
        Quote and raw capture root.
    since : datetime
        Oldest accepted capture time.

    Returns
    -------
    dict[str, dict]
        JSON-safe opportunities by identifier, best first.
    """
    quotes = [item for item in latest_quotes(data_dir) if capture_timestamp(item) >= since]
    found = filtered_candidates([json_opportunity(item) for item in find_opportunities(quotes)])
    return {opportunity_id(item): item for item in found}


def classify(tracked: dict[str, dict], fresh: dict[str, dict], failed: set[str]) -> CheckResult:
    """
    Sort tracked opportunities by whether they are still available.

    Parameters
    ----------
    tracked : dict[str, dict]
        Previously reported opportunities by identifier.
    fresh : dict[str, dict]
        Opportunities found with fresh odds, by identifier.
    failed : set[str]
        Providers that could not be recaptured.

    Returns
    -------
    CheckResult
        Available opportunities with fresh odds, and the others as last seen.
    """
    available = [item for identifier, item in fresh.items() if identifier in tracked]
    missing = [item for identifier, item in tracked.items() if identifier not in fresh]
    unverified = [item for item in missing if opportunity_providers([item], failed)]
    gone = [item for item in missing if item not in unverified]
    return CheckResult(available, gone, unverified)


def recheck(tracked: dict[str, dict], data_dir: Path, tracking_file: Path) -> CheckResult:
    """
    Recapture the involved providers and update the tracked opportunities.

    Parameters
    ----------
    tracked : dict[str, dict]
        Previously reported opportunities by identifier.
    data_dir : Path
        Quote and raw capture root.
    tracking_file : Path
        Tracking JSON file.

    Returns
    -------
    CheckResult
        Outcome for every tracked opportunity.
    """
    started = datetime.now(timezone.utc).replace(microsecond=0)
    providers = opportunity_providers(list(tracked.values()), set(provider_names()))
    failed = run_capture_stage(providers, DEFAULT_PARALLEL)
    result = classify(tracked, fresh_opportunities(data_dir, started), set(failed))
    update_tracking(
        tracking_file,
        result.available,
        allowed_ids=set(tracked),
        keep_ids={opportunity_id(item) for item in result.unverified},
    )
    return result


def check_and_reply(
    config: TelegramConfig,
    data_dir: Path = DATA_DIR,
    tracking_file: Path = TRACKING_FILE,
) -> None:
    """
    Answer a check command.

    Parameters
    ----------
    config : TelegramConfig
        Bot settings.
    data_dir : Path
        Quote and raw capture root.
    tracking_file : Path
        Tracking JSON file.

    Raises
    ------
    RunInProgressError
        If a capture run is already using the data directory.
    TelegramError
        If a reply cannot be sent.
    """
    with run_lock(data_dir):
        active = load_tracking(tracking_file).get("active", {})
        tracked = {identifier: entry["opportunity"] for identifier, entry in active.items()}
        if not tracked:
            send_blocks(config, ["There are no tracked opportunities to check."])
            return
        send_blocks(config, [f"Checking {len(tracked)} opportunities, please wait..."])
        result = recheck(tracked, data_dir, tracking_file)
    send_blocks(config, build_check_summary(*result, datetime.now().astimezone()))


def handle_text(config: TelegramConfig, text: str) -> None:
    """
    Answer one message from the linked chat.

    Parameters
    ----------
    config : TelegramConfig
        Bot settings.
    text : str
        Message text.

    Raises
    ------
    TelegramError
        If a reply cannot be sent.
    """
    if text.strip().lower().lstrip("/") != CHECK_COMMAND:
        send_blocks(config, [HELP_TEXT])
        return
    try:
        check_and_reply(config)
    except RunInProgressError as error:
        send_blocks(config, [f"{error} Try again when it finishes."])
    except (OSError, ValueError, KeyError) as error:
        send_blocks(config, [f"The check failed: {error}"])


def accepted_text(update: dict, chat_id: str, not_before: float) -> str | None:
    """
    Extract the text of an update the bot should answer.

    Parameters
    ----------
    update : dict
        Telegram update record.
    chat_id : str
        Linked chat identifier.
    not_before : float
        Oldest accepted send time, as a Unix timestamp.

    Returns
    -------
    str | None
        Message text, or None when the update must be ignored.

    Note
    ----
    Anyone can write to a bot, so other chats are ignored.
    """
    message = update.get("message", {})
    if str(message.get("chat", {}).get("id")) != chat_id:
        return None
    if message.get("date", 0) < not_before:
        return None
    return message.get("text")


def listen(config: TelegramConfig) -> None:
    """
    Answer messages from the linked chat until interrupted.

    Parameters
    ----------
    config : TelegramConfig
        Bot settings.

    Note
    ----
    Messages sent while a check runs are dropped, so repeated taps do not queue
    several scrapes.
    """
    offset = 0
    not_before = time.time() - MAX_COMMAND_AGE_SECONDS
    while True:
        try:
            payload = {"offset": offset, "timeout": POLL_SECONDS}
            for update in call_api(config.token, "getUpdates", payload):
                offset = update["update_id"] + 1
                text = accepted_text(update, config.chat_id, not_before)
                if text is not None:
                    handle_text(config, text)
                    not_before = int(time.time())
        except TelegramError as error:
            print(error, file=sys.stderr)
            time.sleep(RETRY_SECONDS)


def main() -> int:
    """
    Start the bot.

    Returns
    -------
    int
        Zero when stopped by the user, one when Telegram is not usable.
    """
    config = load_config()
    if not config.chat_id:
        print("Link your chat first; see 'Telegram messages' in README.md.", file=sys.stderr)
        return 1
    menu = [{"command": CHECK_COMMAND, "description": "Recheck the tracked opportunities"}]
    try:
        call_api(config.token, "setMyCommands", {"commands": menu})
        print("Bot listening. Press Ctrl+C to stop.", flush=True)
        listen(config)
    except TelegramError as error:
        print(error, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Bot stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
