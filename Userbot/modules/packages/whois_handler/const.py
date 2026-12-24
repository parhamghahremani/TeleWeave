"""
Userbot/modules/packages/whois_handler/const.py
═════════════════════════════════════════════════════════════════
Tunable limits for the whois command.

Pure data — the caption length limit and how long a built result stays in
the cache.
═════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

# Logging is provided by Module._log_* helpers; no module-level logger needed.

# Telegram's caption limit for media messages is 1024 characters. If the
# built whois text would exceed this, attaching it as a photo caption would
# either fail or silently truncate server-side — safer to fall back to the
# existing text-only message in that case than to lose information.
_CAPTION_LIMIT = 1024

# How long a built whois result (report + photo) stays in the local
# cache before a fresh lookup is forced again (v3.1.5). Short enough that
# it won't meaningfully mask real-time profile changes; long enough to
# absorb repeated/accidental re-runs of `whois` on the same target within
# a short window without re-issuing GetFull*Request/photo calls.
_CACHE_TTL_SECONDS = 90.0
