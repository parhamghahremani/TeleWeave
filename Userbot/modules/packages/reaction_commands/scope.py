"""
Userbot/modules/packages/reaction_commands/scope.py
═════════════════════════════════════════════════════════════════
The chat kinds a reaction trigger is allowed to fire in, and how that
set is persisted.

The scope set is runtime-configurable (`.reaction_scope`) and stored per
account, in ``reaction_scope.json``. The file format is read and
written here; the module class decides when to call these.

The four kinds are:

- ``private`` — a chat with a person
- ``bot``     — a chat with a bot
- ``group``   — a basic group OR a supergroup/megagroup
- ``channel`` — a broadcast channel

``group`` deliberately covers both legacy basic groups and
supergroups; ``channel`` means broadcast channels only. The
classification itself lives with the module class, because it needs the
client to resolve a peer.
═════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

from Userbot.helpers.utils import read_json_file, write_json_file_atomic

#: The valid scope values, in the order they are shown to the user.
VALID_SCOPES: tuple[str, ...] = ("private", "bot", "group", "channel")

#: The scope active on a fresh install.
DEFAULT_SCOPES: frozenset[str] = frozenset({"bot"})

#: Display labels for the scope values.
SCOPE_LABELS: dict[str, str] = {
    "private": "چت خصوصی (کاربران)",
    "bot":     "چت خصوصی (ربات‌ها)",
    "group":   "گروه و سوپرگروه",
    "channel": "کانال (broadcast)",
}


def read_scope_file(path) -> tuple[set[str] | None, str | None]:
    """
    Read the persisted scope set from *path*.

    Returns ``(scopes, None)`` on success, ``(None, None)`` when the file
    does not exist, and ``(None, reason)`` when it exists but is unusable.
    Unknown scope names are dropped. Never raises.
    """
    data, err = read_json_file(path)
    if err is not None:
        return None, str(err)
    if data is None:
        return None, None
    raw = data.get("active_scopes", [])
    if not isinstance(raw, list):
        return None, "'active_scopes' is not a list"
    return {v for v in raw if isinstance(v, str) and v in VALID_SCOPES}, None


def write_scope_file(path, scopes: set[str] | frozenset[str]) -> Exception | None:
    """
    Atomically persist the scope set to *path*.

    Returns None on success, or the error (the caller logs it).
    """
    return write_json_file_atomic(
        path, {"active_scopes": sorted(scopes)}, indent=2
    )


def format_scope_lines(scopes: set[str]) -> str:
    """Render the scope set as the user-facing checklist."""
    lines = []
    for value in VALID_SCOPES:
        mark = "✅" if value in scopes else "◻️"
        lines.append(f"{mark} `{value}` — {SCOPE_LABELS[value]}")
    return "\n".join(lines)


__all__ = [
    "VALID_SCOPES",
    "DEFAULT_SCOPES",
    "SCOPE_LABELS",
    "read_scope_file",
    "write_scope_file",
    "format_scope_lines",
]
