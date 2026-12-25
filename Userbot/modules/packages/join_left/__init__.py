"""
Userbot/modules/packages/join_left
════════════════════════════════════════════════════════════════
Join / Left / Folder / List / AutoLeave / Join Delay — as a package.

This package is one *logical module* named ``join_left``, exactly like
the single-file module it replaces. The loader discovers it through
this ``__init__.py`` and calls ``create_module(context)`` — the same
contract every single-file module in ``modules/single/`` uses.

Layout
------
``const.py``      tunable numbers (delays, caps, thresholds)
``types.py``      result records (PostJoinResult, EnsureResult, …)
``entities.py``   pulling chat identifiers out of free-form text
``folders.py``    the joined* folders and the exclude_archived protection
``post_join.py``  mute + archive right after a join
``joining.py``    joining one chat, per identifier kind
``pacing.py``     delays, FloodWait slow-down and `human` cooldowns
``leave.py``      leaving everything and resetting the folders
``handlers.py``   the JoinLeft class — dispatch and the join/left flows
``info.py``       help texts and metadata (data only, no imports)

Why the split
-------------
``handlers.py`` holds the module state; the other files are functions over
plain arguments (``pacing.Pacer`` keeps state for one batch only). That means
the interesting pieces — folder handling, post-join actions, entity
extraction — can be read (and reasoned about) without walking through
the whole command flow, and a change to one of them cannot
accidentally alter another.

The metadata lives in ``info.py`` because it is the one part of a
module that is edited most often (help texts) and is pure data. It
imports nothing, so an import cycle is structurally impossible.

Contract with the loader
------------------------
``create_module(context)`` is the module-level factory the loader
looks for. ``help_text`` / ``help_extra`` / ``category`` / ``desc``
are copied onto the class below, because ``help_handler.py`` reads
them off the *instance* (``getattr(instance, "help_text", "")``) and
``core/loader.py`` reads ``help_extra`` for its oversized-help
warning. Setting them on the class is what makes both work.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

from Userbot.core.context import ModuleContext
from Userbot.modules._infra.base import Module
from Userbot.modules.packages.join_left.handlers import JoinLeft
from Userbot.modules.packages.join_left.info import (
    category,
    desc,
    help_extra,
    help_text,
    name,
)

# Copy the metadata onto the class. `help_handler.py` and `core/loader.py`
# both read these off the instance, so they must be class attributes —
# not module-level names.
JoinLeft.name = name
JoinLeft.category = category
JoinLeft.desc = desc
JoinLeft.help_text = help_text
JoinLeft.help_extra = help_extra


def create_module(context: ModuleContext) -> Module:
    """Factory the loader calls to build this module for one account."""
    return JoinLeft(context)


__all__ = [
    "JoinLeft",
    "create_module",
    # Metadata
    "name",
    "category",
    "desc",
    "help_text",
    "help_extra",
]
