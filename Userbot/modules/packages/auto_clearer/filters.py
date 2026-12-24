"""
Userbot/modules/packages/auto_clearer/filters.py
═════════════════════════════════════════════════════════════════
The message-type filters auto-clear understands, and the scope rules.

Pure data plus small helpers — no state, no client, no I/O. The
scope numbers are the same everywhere in the project:

- 1 = bot messages only
- 2 = the user's own messages only
- 3 = both
═════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

from Userbot.helpers.utils import MEDIA_TYPES

# ── Type / scope constants ────────────────────────────────────────────────────
# The type lists are owned by helpers.utils (they match classify_message()).

_SCOPES: frozenset[int] = frozenset({1, 2, 3})


# ── Default per-type settings ─────────────────────────────────────────────────

# F6: Added "other" with state=False (off by default to prevent accidental
# deletion of stickers, voice messages, and other casual message types).
_DEFAULT: dict[str, dict] = {
    "file":  {"state": False, "scope": 3},
    "vid":   {"state": False, "scope": 3},
    "pic":   {"state": False, "scope": 3},
    "link":  {"state": False, "scope": 3},
    "txt":   {"state": False, "scope": 3},
    "media": {"state": False, "scope": 3},
    "other": {"state": False, "scope": 3},
}


def _default_entry() -> dict[str, dict]:
    """Return a fresh copy of the default settings dict."""
    return {k: v.copy() for k, v in _DEFAULT.items()}


# ── Scope check helper ───────────────────────────────────────────────────────

def _scope_matches(scope: int, msg) -> bool:
    """
    Return True if *scope* allows deleting *msg*.

    Only used in bot chats, where an outgoing message is the user's and an
    incoming one is the bot's: 1 = bot, 2 = self, 3 = both.
    """
    outgoing = bool(getattr(msg, "out", False))
    if scope == 1:
        return not outgoing
    if scope == 2:
        return outgoing
    return scope == 3


# ── Filter matching ──────────────────────────────────────────────────────────

def _matching_filter(msg_type: str, msg, settings: dict[str, dict]) -> str | None:
    """
    Return the first active filter in *settings* that selects this message.

    *msg_type* is ``classify_message(msg)``, computed once by the caller.
    The `media` composite selects pic, vid and file.
    """
    for ftype, cfg in settings.items():
        if not cfg["state"] or not _scope_matches(cfg["scope"], msg):
            continue
        if ftype == msg_type or (ftype == "media" and msg_type in MEDIA_TYPES):
            return ftype
    return None
