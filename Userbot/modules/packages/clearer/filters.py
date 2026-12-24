"""
Userbot/modules/packages/clearer/filters.py
═════════════════════════════════════════════════════════════════
The type filters `clear` understands, and the argument parser.

Pure data plus the argument parser — no state, no client, no I/O. The
module class uses these; nothing here knows about the module.

v3.2.5: `clear all` was broken by the 3.2.3 refactor. `VALID_ARGS` had
been derived from `FILTER_TYPES` — the list of message TYPES — but
`all` is a KEY of `TYPE_FILTERS` (the composite filter covering every
type), not a type. The strict validation therefore rejected `clear all`
before it ever reached the scan, and the command produced no output at
all. `VALID_ARGS` is now derived from the keys of `TYPE_FILTERS`, so it
cannot drift from the filter table again.
══════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from Userbot.helpers.utils import MEDIA_TYPES, MESSAGE_TYPES

# ── Type filters ─────────────────────────────────────────────────────────────

#: Maps command argument → set of classified types to delete.
#: `clear` (no argument) is equivalent to `clear txt link`.
#: `clear media` = pic + vid + file (does NOT include `link`).
#:
#: v3.2.2 (B-14): the "media" and "all" composites are now derived from the
#: canonical type lists in helpers.utils instead of being hand-written
#: copies. The old literals were a fifth and sixth place a message type had
#: to be added to whenever classify_message() learned a new one — a new type
#: would have silently been missing from `clear all`.
TYPE_FILTERS: dict[str, set[str]] = {
    # Default: text + link messages (most common cleanup use-case)
    "default": {"txt", "link"},

    # Single-type filters
    "txt":   {"txt"},
    "link":  {"link"},
    "pic":   {"pic"},
    "vid":   {"vid"},
    "file":  {"file"},

    # Composite filters
    "media": set(MEDIA_TYPES),   # Real media only — no `link`
    "all":   set(MESSAGE_TYPES),
}


# ── Valid command arguments ──────────────────────────────────────────────────

#: Any argument not in this set causes the command to be silently ignored.
#:
#: v3.2.3: this was derived from ``FILTER_TYPES`` (the list of message
#: TYPES), which is the wrong source. ``all`` is a KEY of
#: ``TYPE_FILTERS`` — a composite filter — not a message type, so it was
#: missing from the set and `clear all` was rejected by the strict
#: validation and silently did nothing. The set is now derived from the
#: keys of ``TYPE_FILTERS`` (the things a user can actually type, minus
#: the internal ``default`` alias) plus the two scope filters, so it can
#: never drift from the filter table again.
VALID_ARGS: frozenset[str] = frozenset(
    (set(TYPE_FILTERS) - {"default"}) | {
        # Scope filters
        "self", "bot",
    }
)


# ── File format filters ────────────────────────────────────────────────────

# One argument token. A bracketed filter may contain spaces; anything glued
# to its closing bracket makes the whole run one (invalid) token.
_TOKEN = re.compile(r"file[\[(][^\[\]()]*[\])](?!\S)|\S+")
# file[...] or file(...), with matching brackets and no nesting.
_FILE_FORMAT = re.compile(r"file(?:\[([^\[\]()]*)\]|\(([^\[\]()]*)\))")
_EXTENSION = re.compile(r"[\w+\-]+(?:\.[\w+\-]+)*")


@dataclass(frozen=True, slots=True)
class FileFormatFilter:
    """
    Filter for file-type messages based on file extension.

    Attributes:
        mode: "include" (square brackets) or "exclude" (parentheses)
        extensions: lowercase extensions without the leading dot; may be
            multi-part (e.g. {"zip", "tar.gz"})
    """
    mode: str          # "include" | "exclude"
    extensions: frozenset[str]

    def selects(self, file_name: str) -> bool:
        """True if a file with this name should be deleted."""
        name = file_name.strip().lower()
        listed = any(name.endswith("." + ext) for ext in self.extensions)
        return listed if self.mode == "include" else not listed


@dataclass(frozen=True, slots=True)
class ClearRequest:
    target_types: frozenset[str]
    scope: str                              # "all" | "self" | "bot"
    file_filter: FileFormatFilter | None


def parse_file_format(arg: str) -> FileFormatFilter | None:
    """Parse ``file[..]`` / ``file(..)``; None if *arg* is not exactly valid."""
    match = _FILE_FORMAT.fullmatch(arg)
    if not match:
        return None
    include, exclude = match.groups()
    body = include if include is not None else exclude
    extensions = [e.strip().lstrip(".") for e in re.split("[,،]", body.lower())]
    # An empty or malformed item must never widen what gets deleted.
    if not all(_EXTENSION.fullmatch(e) for e in extensions):
        return None
    return FileFormatFilter(
        mode="include" if include is not None else "exclude",
        extensions=frozenset(extensions),
    )


def parse_args(text: str) -> ClearRequest | None:
    """
    Parse everything after ``clear``. Returns None if anything is invalid or
    contradictory (two scopes, two format filters).
    """
    types: list[str] = []
    scopes: set[str] = set()
    file_filters: set[FileFormatFilter] = set()

    for token in _TOKEN.findall(text.lower()):
        if token in ("self", "bot"):
            scopes.add(token)
        elif token in VALID_ARGS:
            types.append(token)
        else:
            file_filter = parse_file_format(token)
            if file_filter is None:
                return None
            file_filters.add(file_filter)
            types.append("file")

    if len(scopes) > 1 or len(file_filters) > 1:
        return None

    scope = scopes.pop() if scopes else "all"
    if types:
        target = set().union(*(TYPE_FILTERS[t] for t in types))
    else:
        target = TYPE_FILTERS["all" if scope != "all" else "default"]
    return ClearRequest(
        frozenset(target), scope, file_filters.pop() if file_filters else None
    )
