"""
Userbot/core/creation_breaker.py
════════════════════════════════════════════════════════════════
CreationBreaker — Circuit breaker for automated session creation.

Enforces max N creations per 24h sliding window (default: 2).
States: closed (normal) → open (limit hit) → half_open (probe) → closed.

Persists state in sessions.json via SessionStore.save_breaker().
All mutations serialized by SessionStore's asyncio.Lock.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from Userbot.core.logging_setup import get_logger
from Userbot.core.session_store import BreakerState

# Environment helpers
def _env_int(key: str, default: int) -> int:
    """Read *key* from the environment as an int, or *default* on any error."""
    try:
        raw = os.environ.get(key, "").strip()
        return int(raw) if raw else default
    except ValueError:
        return default


log = get_logger(__name__)


class CreationBreaker:
    """
    Circuit breaker for session creation rate limiting.

    Sliding window of 24 hours (86400 seconds). When creations_24h reaches
    max_creations, breaker opens and refuses new creations until window slides
    or a half-open probe succeeds.

    Thread-safety: all public methods are async and serialized by the
    SessionStore lock when called from SessionRotator.
    """

    def __init__(
        self,
        max_creations_per_24h: int | None = None,
        window_seconds: int = 86400,
        half_open_probe_interval: int = 3600,  # 1 hour
    ) -> None:
        # Allow override via environment variable SESSION_MAX_CREATIONS_24H
        if max_creations_per_24h is None:
            max_creations_per_24h = _env_int("SESSION_MAX_CREATIONS_24H", 2)
        self._max_creations = max_creations_per_24h
        self._window_seconds = window_seconds
        self._half_open_probe_interval = half_open_probe_interval
        if max_creations_per_24h < 1:
            raise ValueError("max_creations_per_24h must be at least 1")
        if window_seconds < 1 or half_open_probe_interval < 1:
            raise ValueError("breaker time intervals must be positive")
        self._state = BreakerState()
        self._lock = asyncio.Lock()
        self._half_open_probe_in_flight = False

    # ── Public API ──────────────────────────────────────────────────────────────

    def load_state(self, state: BreakerState) -> None:
        """Load persisted breaker state from sessions.json.

        Creates a deep copy to prevent external mutation of the passed state
        from affecting the breaker's internal state.
        Auto-resets if open_until is in the past.
        """
        # Check if open_until is in the past — auto-reset to half_open
        loaded_state = state.state
        loaded_open_until = state.open_until
        if state.state == "open" and state.open_until is not None:
            try:
                open_until = datetime.fromisoformat(state.open_until.replace("Z", "+00:00"))
                if datetime.now(timezone.utc) >= open_until:
                    # Time has passed — transition to half_open
                    loaded_state = "half_open"
                    loaded_open_until = None
                    log.info("CreationBreaker: load_state — open_until expired, transitioning to half_open")
            except Exception:
                pass  # If parsing fails, keep original state

        self._half_open_probe_in_flight = False
        self._state = BreakerState(
            state=loaded_state,
            open_until=loaded_open_until,
            failures=state.failures,
            creations_24h=list(state.creations_24h)
        )
        # Prune old timestamps on load
        self._prune_old()

    def get_state(self) -> BreakerState:
        """Get current state for persistence."""
        self._prune_old()
        return self._state

    async def can_create(self) -> bool:
        """
        Check if a new session creation is allowed.

        Returns True if allowed (breaker closed or half-open probe time).
        Returns False if breaker open and not yet time for probe.
        Auto-transitions from open to half_open if open_until expired.
        """
        async with self._lock:
            self._prune_old()

            if self._state.state == "closed":
                return len(self._state.creations_24h) < self._max_creations

            if self._state.state == "open":
                # Check if it's time for a half-open probe
                if self._state.open_until is not None:
                    open_until = datetime.fromisoformat(self._state.open_until.replace("Z", "+00:00"))
                    if datetime.now(timezone.utc) >= open_until:
                        # Transition to half-open
                        self._state = BreakerState(
                            state="half_open",
                            open_until=None,
                            failures=self._state.failures,
                            creations_24h=self._state.creations_24h,
                        )
                        log.info("CreationBreaker: transitioning to half_open")
                        self._half_open_probe_in_flight = True
                        return True
                else:
                    # open state but no open_until - treat as half_open
                    self._state = BreakerState(
                        state="half_open",
                        open_until=None,
                        failures=self._state.failures,
                        creations_24h=self._state.creations_24h,
                    )
                    log.info("CreationBreaker: open without open_until, transitioning to half_open")
                    self._half_open_probe_in_flight = True
                    return True
                return False

            if self._state.state == "half_open":
                # Exactly one caller may own the half-open probe at a time.
                if self._half_open_probe_in_flight:
                    return False
                self._half_open_probe_in_flight = True
                return True

            return False

    async def record_creation(self) -> None:
        """Record a successful session creation."""
        async with self._lock:
            now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            was_half_open = self._state.state == "half_open"
            self._state.creations_24h.append(now_iso)
            self._prune_old()
            self._half_open_probe_in_flight = False

            if was_half_open:
                # A successful probe restores the breaker, while the sliding
                # window still prevents further creations if its quota is full.
                self._state = BreakerState(
                    state="closed",
                    open_until=None,
                    failures=0,
                    creations_24h=self._state.creations_24h,
                )
                log.info("CreationBreaker: half-open probe succeeded → CLOSED")
            elif len(self._state.creations_24h) >= self._max_creations:
                # Open the breaker
                next_window = datetime.now(timezone.utc).timestamp() + self._window_seconds
                open_until_iso = datetime.fromtimestamp(next_window, tz=timezone.utc).isoformat().replace("+00:00", "Z")
                self._state = BreakerState(
                    state="open",
                    open_until=open_until_iso,
                    failures=self._state.failures + 1,
                    creations_24h=self._state.creations_24h,
                )
                log.warning(
                    "CreationBreaker: OPENED — max creations (%d/24h) reached. "
                    "Next probe at %s",
                    self._max_creations, open_until_iso,
                )
            else:
                log.info(
                    "CreationBreaker: creation recorded (%d/%d in window)",
                    len(self._state.creations_24h), self._max_creations,
                )

    async def record_failure(self) -> None:
        """Record a failed creation attempt (probe failed in half-open)."""
        async with self._lock:
            if self._state.state == "half_open":
                self._half_open_probe_in_flight = False
                # Probe failed — stay open, schedule next probe
                next_probe = datetime.now(timezone.utc).timestamp() + self._half_open_probe_interval
                open_until_iso = datetime.fromtimestamp(next_probe, tz=timezone.utc).isoformat().replace("+00:00", "Z")
                self._state = BreakerState(
                    state="open",
                    open_until=open_until_iso,
                    failures=self._state.failures + 1,
                    creations_24h=self._state.creations_24h,
                )
                log.warning(
                    "CreationBreaker: half-open probe failed, staying OPEN. "
                    "Next probe at %s",
                    open_until_iso,
                )
            elif self._state.state == "closed":
                # Failure during normal operation — increment failures
                self._state = BreakerState(
                    state="closed",
                    open_until=None,
                    failures=self._state.failures + 1,
                    creations_24h=self._state.creations_24h,
                )

    async def record_success(self) -> None:
        """Record a successful probe (half-open → closed)."""
        async with self._lock:
            if self._state.state == "half_open":
                self._half_open_probe_in_flight = False
                self._state = BreakerState(
                    state="closed",
                    open_until=None,
                    failures=0,  # Reset failures on successful recovery
                    creations_24h=self._state.creations_24h,
                )
                log.info("CreationBreaker: half-open probe succeeded → CLOSED")

    # ── Internal ────────────────────────────────────────────────────────────────

    def _prune_old(self) -> None:
        """Remove timestamps older than the sliding window."""
        cutoff = datetime.now(timezone.utc).timestamp() - self._window_seconds
        new_creations = [
            ts for ts in self._state.creations_24h
            if datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() > cutoff
        ]
        if new_creations != self._state.creations_24h:
            self._state = BreakerState(
                state=self._state.state,
                open_until=self._state.open_until,
                failures=self._state.failures,
                creations_24h=new_creations,
            )


__all__ = ["CreationBreaker"]