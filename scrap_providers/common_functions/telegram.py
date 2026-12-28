"""
Send messages through a Telegram bot, and link the bot to a chat.

Usage
-----
    python -m scrap_providers.common_functions.telegram --setup
    python -m scrap_providers.common_functions.telegram --test
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Iterable, NamedTuple

# What: File holding the bot credentials.
# Business rule: The token controls the bot, so it stays in a git-ignored file.
# Format: Absolute path of a KEY=value text file at the repository root.
ENV_FILE = Path(__file__).resolve().parents[2] / ".env"

# What: Setting names for the bot token and the destination chat.
# Use case: Shared by the .env file and process environment variables.
# Format: Uppercase environment-variable names.
TOKEN_KEY = "TELEGRAM_BOT_TOKEN"
CHAT_ID_KEY = "TELEGRAM_CHAT_ID"

# What: Shape of a bot token issued by BotFather.
# Business rule: Reject malformed values before they are placed in a URL.
# Format: Compiled regular expression for "<bot id>:<secret>".
TOKEN_PATTERN = re.compile(r"\d+:[A-Za-z0-9_-]+")

# What: Telegram Bot API root.
# Use case: Every bot call is addressed below this URL.
# Format: Absolute HTTPS URL without a trailing slash.
API_URL = "https://api.telegram.org"

# What: Longest text sent in one message.
# Business rule: Telegram rejects texts over 4096 UTF-16 units; the margin covers
# emoji, which count as two.
# Format: Number of characters.
MAX_MESSAGE_LENGTH = 3800

# What: Longest wait for one Telegram call.
# Business rule: A notification problem must not hang a finished run.
# Format: Seconds.
REQUEST_TIMEOUT_SECONDS = 20


class TelegramError(Exception):
    """
    Report missing configuration or a failed Telegram call.
    """


class TelegramConfig(NamedTuple):
    """
    Hold the bot credentials and the destination chat.
    """

    token: str
    chat_id: str


def read_env_file(path: Path) -> dict[str, str]:
    """
    Read KEY=value settings from a text file.

    Parameters
    ----------
    path : Path
        Settings file; a missing file yields no settings.

    Returns
    -------
    dict[str, str]
        Setting values by name.
    """
    if not path.is_file():
        return {}
    settings: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        name, separator, value = line.partition("=")
        if separator and not name.lstrip().startswith("#"):
            settings[name.strip()] = value.strip().strip("\"'")
    return settings


def load_config(path: Path = ENV_FILE) -> TelegramConfig:
    """
    Load the bot settings, preferring process environment variables.

    Parameters
    ----------
    path : Path
        Settings file.

    Returns
    -------
    TelegramConfig
        Bot settings; missing values are empty strings.
    """
    settings = {**read_env_file(path), **os.environ}
    return TelegramConfig(settings.get(TOKEN_KEY, ""), settings.get(CHAT_ID_KEY, ""))


def call_api(token: str, method: str, payload: dict) -> object:
    """
    Call one Telegram Bot API method.

    Parameters
    ----------
    token : str
        Bot token.
    method : str
        Bot API method name.
    payload : dict
        JSON-safe method parameters.

    Returns
    -------
    object
        The "result" value of the response.

    Raises
    ------
    TelegramError
        If the token is malformed or the call fails.

    Note
    ----
    The URL contains the token, so error messages never include it. A long-poll
    "timeout" in the payload extends the wait accordingly.
    """
    if not TOKEN_PATTERN.fullmatch(token):
        raise TelegramError(f"{TOKEN_KEY} is missing or malformed in {ENV_FILE}")
    request = urllib.request.Request(
        f"{API_URL}/bot{token}/{method}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    wait = REQUEST_TIMEOUT_SECONDS + payload.get("timeout", 0)
    try:
        with urllib.request.urlopen(request, timeout=wait) as response:
            return json.load(response)["result"]
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")
        raise TelegramError(f"{method} failed: HTTP {error.code} {detail}") from None
    except (OSError, ValueError, KeyError) as error:
        raise TelegramError(f"{method} failed: {error}") from None


def pack_messages(blocks: Iterable[str]) -> list[str]:
    """
    Join text blocks into as few messages as the length limit allows.

    Parameters
    ----------
    blocks : Iterable[str]
        Text blocks, each kept whole unless it alone exceeds the limit.

    Returns
    -------
    list[str]
        Message texts in the original order.
    """
    messages: list[str] = []
    for block in blocks:
        text = block[:MAX_MESSAGE_LENGTH]
        if messages and len(messages[-1]) + len(text) + 2 <= MAX_MESSAGE_LENGTH:
            messages[-1] += "\n\n" + text
        else:
            messages.append(text)
    return messages


def send_blocks(config: TelegramConfig, blocks: Iterable[str]) -> None:
    """
    Send text blocks to the configured chat.

    Parameters
    ----------
    config : TelegramConfig
        Bot settings.
    blocks : Iterable[str]
        Text blocks to send.

    Raises
    ------
    TelegramError
        If the chat is not configured or a call fails.
    """
    if not config.chat_id:
        raise TelegramError(f"{CHAT_ID_KEY} is not set; run this module with --setup")
    for text in pack_messages(blocks):
        payload = {
            "chat_id": config.chat_id,
            "text": text,
            "link_preview_options": {"is_disabled": True},
        }
        call_api(config.token, "sendMessage", payload)


def private_chats(updates: Iterable[dict]) -> dict[str, str]:
    """
    Collect the private chats that have written to the bot.

    Parameters
    ----------
    updates : Iterable[dict]
        Telegram update records.

    Returns
    -------
    dict[str, str]
        Sender first names by chat identifier.
    """
    chats = (update.get("message", {}).get("chat", {}) for update in updates)
    return {
        str(chat["id"]): chat.get("first_name", "")
        for chat in chats
        if chat.get("type") == "private"
    }


def save_chat_id(path: Path, chat_id: str) -> None:
    """
    Store the destination chat in the settings file.

    Parameters
    ----------
    path : Path
        Settings file; its other lines are preserved.
    chat_id : str
        Telegram chat identifier.
    """
    current = path.read_text(encoding="utf-8-sig").splitlines() if path.is_file() else []
    kept = [line for line in current if line.partition("=")[0].strip() != CHAT_ID_KEY]
    path.write_text("\n".join([*kept, f"{CHAT_ID_KEY}={chat_id}"]) + "\n", encoding="utf-8")


def link_chat(token: str, path: Path = ENV_FILE) -> str:
    """
    Link the bot to the one private chat that has written to it.

    Parameters
    ----------
    token : str
        Bot token.
    path : Path
        Settings file that receives the chat identifier.

    Returns
    -------
    str
        Linked chat identifier.

    Raises
    ------
    TelegramError
        If no chat, or more than one, has written to the bot.

    Note
    ----
    Anyone can write to a bot, so an ambiguous choice is left to the user.
    """
    chats = private_chats(call_api(token, "getUpdates", {}))
    if not chats:
        raise TelegramError("No messages found. Send your bot any message, then retry.")
    if len(chats) > 1:
        options = ", ".join(f"{chat_id} ({name})" for chat_id, name in chats.items())
        raise TelegramError(f"Several chats found; set {CHAT_ID_KEY} in {path}: {options}")
    chat_id = next(iter(chats))
    save_chat_id(path, chat_id)
    return chat_id


def build_parser() -> argparse.ArgumentParser:
    """
    Build the bot command-line parser.

    Returns
    -------
    argparse.ArgumentParser
        Configured parser.
    """
    parser = argparse.ArgumentParser(description="Set up or test the Telegram bot.")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--setup", action="store_true", help="Link your chat and test it.")
    action.add_argument("--test", action="store_true", help="Send a test message.")
    return parser


def main() -> int:
    """
    Run the requested bot command.

    Returns
    -------
    int
        Zero on success, one when Telegram is not usable.
    """
    args = build_parser().parse_args()
    config = load_config()
    try:
        if args.setup:
            config = config._replace(chat_id=link_chat(config.token))
        send_blocks(config, ["AI-apuestas: Telegram messages are working."])
    except TelegramError as error:
        print(error, file=sys.stderr)
        return 1
    print("Test message sent.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
