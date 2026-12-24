"""
Userbot/modules/packages/reaction_commands/const.py
═════════════════════════════════════════════════════════════════
Tunable numbers for the reaction funnel. Pure data.
═════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

#: How many (chat, message) reaction states are remembered (and persisted).
#: On overflow the oldest are evicted down to half.
_MAX_TRACKED_MESSAGES = 1000

#: An identical (chat, message, emoji) trigger is ignored for this many
#: seconds after it fires, so a quick remove-and-re-add runs only once.
_REACTION_COOLDOWN_SECONDS = 30.0

#: Cap on cooldown entries; same eviction rule as above.
_MAX_TRACKED_COOLDOWNS = 1000

#: A reaction dated this many seconds before the module started is old and
#: never runs a command. The margin absorbs local/server clock differences.
_STALE_REACTION_MARGIN_SECONDS = 300.0

#: Interval of the DEBUG-level "still alive" log line.
_HEARTBEAT_INTERVAL_SECONDS = 300.0
