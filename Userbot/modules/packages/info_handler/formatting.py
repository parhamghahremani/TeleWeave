"""
Userbot/modules/packages/info_handler/formatting.py
═════════════════════════════════════════════════════════════════
HTML building blocks for the report.

The report is sent with ``parse_mode="html"`` and every value taken from a
message is escaped and length-capped here, so user content can neither
break the formatting nor push the report over Telegram's size limit.
═════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

from html import escape

from Userbot.helpers.utils import truncate


def text(value, limit: int = 200) -> str:
    """Escaped, capped, single-line plain text."""
    return escape(truncate(" ".join(str(value).split()), limit), quote=False)


def code(value, limit: int = 200) -> str:
    return f"<code>{text(value, limit)}</code>"


def field(label: str, value, limit: int = 200) -> str:
    """``• Label: value`` with the value in monospace."""
    return f"• {label}: {code(value, limit)}"
