"""
Userbot/core/creation_breaker.py
════════════════════════════════════════════════════════════════
CreationBreaker — Circuit breaker for automated session creation.

Enforces max N creations per 24h sliding window (default: 2).
States: closed (normal) → open (limit hit) → half_open (probe) → closed.

Persists state in sessions.json via SessionStore.save_breaker().

Preferred usage — the context manager guarantees the reservation is always
released, whatever happens inside the block (error, cancellation, shutdown):

    try:
        async with breaker.attempt():
            session_string = await create_session_via_telegram()
    except CreationBlockedError as exc:
        ...  # exc.wait_seconds says when to try again; do NOT create anyway
    # leaving the block normally records a creation, an exception records a failure

Window semantics: the breaker opens when the quota is reached and stays open
until the OLDEST creation in the window ages out (``oldest + window``) —
the moment the sliding window really frees a slot — not 24h after the latest
creation.

Concurrency: public methods are async and serialized by an asyncio.Lock;
the lock protects against interleaving at ``await`` points (this class is
not thread-safe). The state transitions themselves are synchronous, so
the context manager can release its reservation even while being cancelled.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import asyncio
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import AsyncIterator, Optional

from Userbot.core.exceptions import CreationBlockedError
from Userbot.core.logging_setup import get_logger
from Userbot.core.session_store import BreakerState

log = get_logger(__name__)

_DEFAULT_MAX_CREATIONS = 2


# Environment helpers
def _env_int(key: str, default: int) -> int:
    """Read *key* from the environment as an int, or *default* on any error."""
    try:
        raw = os.environ.get(key, "").strip()
        return int(raw) if raw else default
    except ValueError:
        return default


def _parse_ts(value: str) -> Optional[float]:
    """ISO-8601 ('Z' or offset; naive is read as UTC) → epoch seconds, or None if unparsable."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _to_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _now() -> float:
    return datetime.now(timezone.utc).timestamp()


class CreationBreaker:
    """
    Circuit breaker for session creation rate limiting.

    Sliding window of 24 hours (86400 seconds). When the creations in the
    window reach max_creations, the breaker opens and refuses new creations
    until the window frees a slot and a half-open probe succeeds.
    """

    def __init__(
        self,
        max_creations_per_24h: int | None = None,
        window_seconds: int = 86400,
        half_open_probe_interval: int = 3600,  # 1 hour
        probe_lease_seconds: int = 900,
    ) -> None:
        # Allow override via environment variable SESSION_MAX_CREATIONS_24H
        if max_creations_per_24h is None:
            max_creations_per_24h = _env_int("SESSION_MAX_CREATIONS_24H", _DEFAULT_MAX_CREATIONS)
            if max_creations_per_24h < 1:
                # A bad environment value must not crash startup.
                log.warning(
                    "SESSION_MAX_CREATIONS_24H=%d is invalid (must be >= 1) — using %d",
                    max_creations_per_24h, _DEFAULT_MAX_CREATIONS,
                )
                max_creations_per_24h = _DEFAULT_MAX_CREATIONS
        if max_creations_per_24h < 1:
            raise ValueError("max_creations_per_24h must be at least 1")
        if window_seconds < 1 or half_open_probe_interval < 1 or probe_lease_seconds < 1:
            raise ValueError("breaker time intervals must be positive")
        self._max_creations = max_creations_per_24h
        self._window_seconds = window_seconds
        self._half_open_probe_interval = half_open_probe_interval
        self._probe_lease_seconds = probe_lease_seconds
        self._state = BreakerState()
        self._lock = asyncio.Lock()
        self._half_open_probe_in_flight = False
        self._probe_started_at: Optional[float] = None  # monotonic
        self._inflight = 0  # attempt() reservations in closed state
        self._warned_bad_ts = False

    # ── Public API ──────────────────────────────────────────────────────────────

    def load_state(self, state: BreakerState) -> None:
        """Load persisted breaker state from sessions.json.

        Works on a private copy (the persisted object is never mutated).
        An 'open' state whose ``open_until`` is in the past becomes
        'half_open'; an unparsable ``open_until`` is replaced by a finite
        conservative value instead of being kept (it used to crash later).
        """
        loaded_state = state.state
        loaded_open_until = state.open_until
        if state.state == "open" and state.open_until is not None:
            until = _parse_ts(state.open_until)
            if until is None:
                loaded_open_until = _to_iso(_now() + self._half_open_probe_interval)
                log.warning("CreationBreaker: load_state — unparsable open_until, re-armed for %ds",
                            self._half_open_probe_interval)
            elif _now() >= until:
                loaded_state = "half_open"
                loaded_open_until = None
                log.info("CreationBreaker: load_state — open_until expired, transitioning to half_open")

        self._half_open_probe_in_flight = False
        self._probe_started_at = None
        self._inflight = 0
        self._state = BreakerState(
            state=loaded_state,
            open_until=loaded_open_until,
            failures=state.failures,
            creations_24h=list(state.creations_24h),
        )
        self._prune_old()

    def get_state(self) -> BreakerState:
        """Get a COPY of the current state for persistence/inspection."""
        self._prune_old()
        s = self._state
        return BreakerState(state=s.state, open_until=s.open_until, failures=s.failures,
                            creations_24h=list(s.creations_24h))

    async def can_create(self) -> bool:
        """
        Check if a new session creation is allowed.

        Returns True if allowed (breaker closed with quota left, or a
        half-open probe is due — in which case the probe is RESERVED for the
        caller, who must then call record_creation()/record_failure()).
        Returns False if the breaker is open and not yet time for a probe.

        Prefer :meth:`attempt`, which cannot leak the probe reservation.
        """
        async with self._lock:
            self._prune_old()
            self._expire_open()

            if self._state.state == "closed":
                return len(self._state.creations_24h) < self._max_creations
            if self._state.state == "open":
                return False
            # half_open: exactly one caller may own the probe at a time.
            return self._reserve_probe()

    async def next_allowed_in(self) -> float:
        """Seconds until a creation may be attempted (0.0 = allowed now). Does not reserve."""
        async with self._lock:
            self._prune_old()
            self._expire_open()
            return self._wait_seconds()

    @asynccontextmanager
    async def attempt(self) -> AsyncIterator[None]:
        """
        Reserve one creation attempt; release it on exit no matter what.

        Raises CreationBlockedError (with ``wait_seconds``) if creation is not
        allowed right now. Leaving the block normally records a successful
        creation; an exception (including cancellation) records a failure.
        """
        async with self._lock:
            self._prune_old()
            self._expire_open()
            wait = self._wait_seconds()
            blocked = wait > 0.0 or self._is_probe_busy() or (
                self._state.state == "closed"
                and len(self._state.creations_24h) + self._inflight >= self._max_creations
            )
            if blocked:
                raise CreationBlockedError(
                    f"Session creation blocked by breaker (state={self._state.state}, wait={wait:.0f}s)",
                    wait_seconds=wait,
                )
            if self._state.state == "half_open":
                self._reserve_probe()
            else:
                self._inflight += 1
            was_half_open = self._state.state == "half_open"

        ok = False
        try:
            yield
            ok = True
        finally:
            # Synchronous on purpose: no await, so it also runs (atomically)
            # while the task is being cancelled.
            if not was_half_open:
                self._inflight = max(0, self._inflight - 1)
            if ok:
                self._record_creation_sync()
            else:
                self._record_failure_sync()

    async def record_creation(self) -> None:
        """Record a successful session creation."""
        async with self._lock:
            self._record_creation_sync()

    async def record_failure(self) -> None:
        """Record a failed creation attempt (probe failed in half-open)."""
        async with self._lock:
            self._record_failure_sync()

    async def block_for(self, seconds: float, reason: str = "") -> None:
        """Open the breaker for *seconds* (e.g. Telegram FloodWait). Persist with save_breaker().

        Never shortens an already longer block.
        """
        async with self._lock:
            until = _now() + max(1.0, float(seconds))
            current = _parse_ts(self._state.open_until) if self._state.open_until else None
            if self._state.state == "open" and current is not None and current > until:
                until = current
            self._half_open_probe_in_flight = False
            self._probe_started_at = None
            self._state = BreakerState(
                state="open",
                open_until=_to_iso(until),
                failures=self._state.failures + 1,
                creations_24h=list(self._state.creations_24h),
            )
            log.warning("CreationBreaker: BLOCKED for %.0fs%s — next attempt at %s",
                        seconds, f" ({reason})" if reason else "", self._state.open_until)

    # ── Internal (synchronous; callers hold the lock or run without awaits) ────

    def _expire_open(self) -> None:
        """open → half_open once ``open_until`` has passed (or is missing)."""
        s = self._state
        if s.state != "open":
            return
        if s.open_until is not None:
            until = _parse_ts(s.open_until)
            if until is None:
                until = _now() + self._half_open_probe_interval  # fail-closed, finite
                self._state = BreakerState(state="open", open_until=_to_iso(until), failures=s.failures,
                                           creations_24h=s.creations_24h)
                return
            if _now() < until:
                return
            log.info("CreationBreaker: transitioning to half_open")
        else:
            log.info("CreationBreaker: open without open_until, transitioning to half_open")
        self._state = BreakerState(state="half_open", open_until=None, failures=s.failures,
                                   creations_24h=s.creations_24h)
        self._half_open_probe_in_flight = False
        self._probe_started_at = None

    def _is_probe_busy(self) -> bool:
        """True while another caller owns the half-open probe (its lease may expire)."""
        if not self._half_open_probe_in_flight:
            return False
        started = self._probe_started_at
        if started is not None and time.monotonic() - started > self._probe_lease_seconds:
            # The owner never reported back (crash/cancel without release).
            log.warning("CreationBreaker: half-open probe lease expired after %ds — reclaiming",
                        self._probe_lease_seconds)
            self._half_open_probe_in_flight = False
            self._probe_started_at = None
            return False
        return True

    def _reserve_probe(self) -> bool:
        if self._is_probe_busy():
            return False
        self._half_open_probe_in_flight = True
        self._probe_started_at = time.monotonic()
        return True

    def _wait_seconds(self) -> float:
        """Seconds until creation could be allowed (0.0 = no time-based block)."""
        s = self._state
        if s.state == "open":
            until = _parse_ts(s.open_until) if s.open_until else None
            return max(0.0, until - _now()) if until is not None else 0.0
        if s.state == "closed" and len(s.creations_24h) >= self._max_creations:
            oldest = self._oldest_epoch()
            return max(0.0, oldest + self._window_seconds - _now()) if oldest is not None else 0.0
        return 0.0

    def _oldest_epoch(self) -> Optional[float]:
        stamps = [e for e in (_parse_ts(t) for t in self._state.creations_24h) if e is not None]
        return min(stamps) if stamps else None

    def _record_creation_sync(self) -> None:
        now = _now()
        was_half_open = self._state.state == "half_open"
        creations = list(self._state.creations_24h)
        creations.append(_to_iso(now))
        self._state = BreakerState(state=self._state.state, open_until=self._state.open_until,
                                   failures=self._state.failures, creations_24h=creations)
        self._prune_old()
        self._half_open_probe_in_flight = False
        self._probe_started_at = None

        if was_half_open:
            # A successful probe restores the breaker, while the sliding
            # window still prevents further creations if its quota is full.
            self._state = BreakerState(state="closed", open_until=None, failures=0,
                                       creations_24h=self._state.creations_24h)
            log.info("CreationBreaker: half-open probe succeeded → CLOSED")
        elif len(self._state.creations_24h) >= self._max_creations:
            oldest = self._oldest_epoch() or now
            open_until_iso = _to_iso(oldest + self._window_seconds)
            self._state = BreakerState(state="open", open_until=open_until_iso,
                                       failures=self._state.failures + 1,
                                       creations_24h=self._state.creations_24h)
            log.warning("CreationBreaker: OPENED — max creations (%d/24h) reached. Next probe at %s",
                        self._max_creations, open_until_iso)
        else:
            log.info("CreationBreaker: creation recorded (%d/%d in window)",
                     len(self._state.creations_24h), self._max_creations)

    def _record_failure_sync(self) -> None:
        if self._state.state == "half_open":
            self._half_open_probe_in_flight = False
            self._probe_started_at = None
            # Probe failed — stay open, schedule next probe
            open_until_iso = _to_iso(_now() + self._half_open_probe_interval)
            self._state = BreakerState(state="open", open_until=open_until_iso,
                                       failures=self._state.failures + 1,
                                       creations_24h=self._state.creations_24h)
            log.warning("CreationBreaker: half-open probe failed, staying OPEN. Next probe at %s", open_until_iso)
        elif self._state.state == "closed":
            # Failure during normal operation — increment failures
            self._state = BreakerState(state="closed", open_until=None,
                                       failures=self._state.failures + 1,
                                       creations_24h=self._state.creations_24h)

    def _prune_old(self) -> None:
        """Remove timestamps older than the sliding window.

        An unparsable timestamp is kept as "just now" (fail-closed: the
        breaker never forgets a creation because its record is damaged).
        """
        cutoff = _now() - self._window_seconds
        kept: list[str] = []
        for ts in self._state.creations_24h:
            epoch = _parse_ts(ts)
            if epoch is None:
                if not self._warned_bad_ts:
                    self._warned_bad_ts = True
                    log.warning("CreationBreaker: unparsable creation timestamp %r treated as 'now'", ts)
                kept.append(_to_iso(_now()))
            elif epoch > cutoff:
                kept.append(ts)
        if kept != self._state.creations_24h:
            self._state = BreakerState(state=self._state.state, open_until=self._state.open_until,
                                       failures=self._state.failures, creations_24h=kept)


__all__ = ["CreationBreaker"]
