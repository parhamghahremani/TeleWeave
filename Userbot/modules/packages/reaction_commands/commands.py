"""
Userbot/modules/packages/reaction_commands/commands.py
═════════════════════════════════════════════════════════════════
Which commands a reaction can run, how they are validated, and how an
emoji is normalised.

The syntax rules are borrowed from the target modules where those
expose them, so `reaction add` accepts what will actually run.
═════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

from typing import NamedTuple

from Userbot.modules.packages.clearer.filters import parse_args
from Userbot.modules.packages.join_left.entities import extract_telegram_entities
from Userbot.modules.packages.whois_handler.handlers import _TARGET_RE


class Target(NamedTuple):
    module: str          # loader name of the module
    method: str          # coroutine that takes the event
    needs_message: bool  # needs the reacted-to message


COMMANDS: dict[str, Target] = {
    "clear": Target("clearer", "_on_command", False),
    "join":  Target("join_left", "_dispatch", True),
    "left":  Target("join_left", "_dispatch", True),
    "info":  Target("info_handler", "_on_command", True),
    "whois": Target("whois_handler", "_on_command", True),
}


def normalize_emoji(emoji: str) -> str:
    """
    Drop the U+FE0F presentation selector. Keyboards send "❤️" while a
    Telegram reaction is usually "❤"; both must compare equal.
    """
    return emoji.replace("\ufe0f", "")


def is_valid_command(command: str) -> bool:
    """True when *command* is something the target module will act on."""
    parts = command.split()
    if not parts:
        return False
    name, args = parts[0].lower(), parts[1:]
    rest = command.split(maxsplit=1)[1] if args else ""

    if name == "clear":
        return parse_args(rest) is not None
    if name == "info":
        return not args
    if name == "whois":
        return not args or (len(args) == 1 and _TARGET_RE.fullmatch(args[0]) is not None)
    if name in ("join", "left"):
        if not args or extract_telegram_entities(rest):
            return True
        if name == "join" and len(args) == 2:
            key, value = args[0].lower(), args[1].lower()
            if key == "mode":
                return value in ("fast", "safe", "human")
            if key == "delay":
                return value.replace(".", "", 1).isdigit()
    return False


__all__ = ["Target", "COMMANDS", "normalize_emoji", "is_valid_command"]
