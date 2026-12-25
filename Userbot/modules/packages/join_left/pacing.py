"""
Userbot/modules/packages/join_left/pacing.py
════════════════════════════════════════════════════════════════
How fast one `join` batch may go: the delay between joins, the
adaptive slow-down after a FloodWait and the `human` mode cooldowns.

One instance per batch; no I/O.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import random

from Userbot.modules.packages.join_left.const import (
    _ADAPTIVE_DECAY,
    _ADAPTIVE_FAST_DECAY,
    _ADAPTIVE_FAST_DECAY_THRESHOLD,
    _ADAPTIVE_MAX_MULT,
    _BATCH_SIZE,
    _BATCHES_BEFORE_LONG,
    _COOLDOWN_LONG,
    _COOLDOWN_SHORT,
    _FLOOD_PAD,
    _JITTER_FACTOR,
    _SMART_DELAYS,
)


def _jitter() -> float:
    return 1.0 + random.uniform(-_JITTER_FACTOR, _JITTER_FACTOR)


class Pacer:
    def __init__(self, mode: str, fixed_delay: float) -> None:
        self.mode = mode
        self.fixed_delay = fixed_delay
        self.smart = mode in ("safe", "human")
        self.batched = mode == "human"
        self.multiplier = 1.0
        self._streak = 0       # successes since the last FloodWait
        self._in_batch = 0
        self._batches = 0

    def success(self) -> None:
        if self.smart and self.multiplier > 1.0:
            fast = self._streak >= _ADAPTIVE_FAST_DECAY_THRESHOLD
            decay = _ADAPTIVE_FAST_DECAY if fast else _ADAPTIVE_DECAY
            self.multiplier = max(1.0, self.multiplier * decay)
        self._streak += 1

    def flood(self, seconds: int) -> tuple[int, str | None]:
        """Register a FloodWait; return (seconds to wait, severity label)."""
        self._streak = 0
        if not self.smart:
            return seconds + _FLOOD_PAD, None
        if seconds < 30:
            buffer, factor, severity = 2, 1.5, "خفیف"
        elif seconds < 300:
            buffer, factor, severity = 10, 3.0, "متوسط"
        else:
            buffer, factor, severity = 60, 5.0, "سنگین ⚠️"
        self.multiplier = min(self.multiplier * factor, _ADAPTIVE_MAX_MULT)
        return seconds + buffer, severity

    def delay(self, join_type: str) -> float:
        """Seconds to wait before the next join."""
        if self.fixed_delay > 0:
            return self.fixed_delay
        if self.mode == "fast":
            return 0.0
        base = _SMART_DELAYS.get(join_type, _SMART_DELAYS["invite_direct"])
        delay = base * self.multiplier * (_jitter() if self.batched else 1.0)
        return max(0.5, delay)

    def cooldown(self) -> tuple[float, str] | None:
        """In `human` mode, (seconds, message) when a batch has just filled."""
        if not self.batched:
            return None
        self._in_batch += 1
        if self._in_batch < _BATCH_SIZE:
            return None
        self._in_batch = 0
        self._batches += 1
        if self._batches % _BATCHES_BEFORE_LONG == 0:
            return _COOLDOWN_LONG * _jitter(), f"☕ استراحت طولانی بعد از {self._batches} دسته"
        return _COOLDOWN_SHORT * _jitter(), f"☕ استراحت کوتاه (دسته {self._batches})"
