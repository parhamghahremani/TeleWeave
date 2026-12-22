"""
Userbot/core/reconnector.py
════════════════════════════════════════════════════════════════
AccountReconnector — per-account connection supervision.

A single sequential loop per account that:
  1. checks the current client (is_connected() + a cheap GetStateRequest),
  2. classifies a failure (classify_exception → FailureClass) and applies the
     rule for that class (RPC timeout vs transport loss vs auth loss vs FloodWait),
  3. on loss: detects the network state (DNS + the endpoint THIS connection
     mode dials), backs off accordingly and rebuilds the client through the
     SessionConnectionManager (one owner per authorization key),
  4. re-registers all module handlers on the new client (without that the
     bot would be connected but "deaf"),
  5. on authorization loss: calls the recovery hook (SessionRotator — failover
     to the standby session) and otherwise waits with an escalating backoff.

Fast reconnect: a background watcher awaits Telethon's ``client.disconnected``
future so a drop is noticed instantly; backoff waits are interruptible by a
cheap TCP probe (never a Telegram API call, so zero FloodWait risk).

Connection lifecycle states are the project-wide ConnectionState enum
(core/structured_logging.py); ``ConnectionLifecycleState`` is kept as an alias.

Environment (read when needed, so values from .env are honoured):
    FAST_RECONNECT_ENABLED                default: true
    FAST_RECONNECT_HEALTHY_INTERVAL       default: 30   (seconds)
    FAST_RECONNECT_MIN_DEGRADED_INTERVAL  default: 5    (seconds)
    FAST_RECONNECT_PROBE_INTERVAL         default: 3    (seconds)
    FAST_RECONNECT_CF_HEALTHY_INTERVAL    default: 10   (cf mode)
    FAST_RECONNECT_CF_MIN_DEGRADED_INTERVAL default: 3  (cf mode)
    AUTH_FAILURE_BACKOFF_START / _MAX     default: 600 / 1800 (seconds)

The version-by-version history of this module lives in CHANGELOG.md.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import asyncio
import os
import ipaddress
import logging
import socket
import sqlite3
import time
from enum import Enum, auto
from typing import TYPE_CHECKING, Awaitable, Callable

from loguru import logger as _loguru_core
from telethon import errors
from telethon.tl.functions.updates import GetStateRequest
from tenacity import (
    RetryError,
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from Userbot.core.logging_setup import get_logger
from Userbot.core.connection_manager import get_connection_manager
from Userbot.core.exceptions import (
    AuthorizationLostError,
    CloseUnknownError,
    DuplicateKeyError,
    KeyQuarantinedError,
)
from Userbot.core.structured_logging import ConnectionState
from Userbot.helpers.utils import flood_seconds

if TYPE_CHECKING:
    from telethon import TelegramClient

    from Userbot.config.models import ConnectionSettings
    from Userbot.core.loader import AccountLoader
    from Userbot.core.telegram_client import AccountClient


# Runtime import for RecoveryResult (used in type alias and logic)
from Userbot.core.session_rotator import RecoveryResult

# Type alias for the recovery hook (ADR-3)
RecoveryHook = Callable[[BaseException], Awaitable[RecoveryResult]]


# ── Fast-reconnect environment configuration ──────────────────────────────────
#
# The module-level constants below are the DEFAULTS (evaluated at import, which
# happens before .env is loaded; a test may monkeypatch them). The accessor
# functions after them re-read the environment when a value is actually used,
# so settings that live only in .env take effect.

def _env_float(key: str, default: float) -> float:
    """Read *key* from the environment as a float, or *default* on any error."""
    try:
        raw = os.environ.get(key, "").strip()
        return float(raw) if raw else default
    except ValueError:
        return default


def _env_bool(key: str, default: bool) -> bool:
    """Read *key* from the environment as a bool, or *default* if unset/unrecognized."""
    raw = os.environ.get(key, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


#: Master switch for the v3.1.1 fast-reconnect behavior (instant disconnect
#: detection + interruptible backoff probing). Set to false to fall back to
#: v3.1.0's pure-polling behavior unchanged.
_FAST_RECONNECT_ENABLED: bool = _env_bool("FAST_RECONNECT_ENABLED", True)

#: Interval when connection is healthy (seconds).
_HEALTHY_INTERVAL: float = _env_float("FAST_RECONNECT_HEALTHY_INTERVAL", 30.0)

#: Minimum interval when degraded (seconds) for direct/socks5 mode.
#: This is the floor for backoff intervals when connection is degraded.
_MIN_DEGRADED_INTERVAL: float = _env_float("FAST_RECONNECT_MIN_DEGRADED_INTERVAL", 5.0)

#: How often the interruptible backoff wait probes connectivity during a
#: NO_INTERNET / TELEGRAM_DOWN / post-RetryError backoff (seconds). A raw
#: TCP connect, never a Telegram API call — see _cheap_probe_online().
_PROBE_INTERVAL: float = _env_float("FAST_RECONNECT_PROBE_INTERVAL", 3.0)

# ─── v3.2.9: CF-mode specific configuration ───────────────────────────────
# Cloudflare WebSocket connections have shorter idle timeouts and need
# more frequent health checks. These are used when ConnectionSettings.is_cf() is True.

#: Health check interval for CF mode when connection appears healthy (seconds).
#: Default 10s (vs 30s for direct/socks5) to detect WebSocket drops faster.
_CF_HEALTHY_INTERVAL: float = _env_float("FAST_RECONNECT_CF_HEALTHY_INTERVAL", 10.0)

#: Minimum degraded interval for CF mode (seconds).
_CF_MIN_DEGRADED_INTERVAL: float = _env_float("FAST_RECONNECT_CF_MIN_DEGRADED_INTERVAL", 3.0)


def _fast_reconnect_enabled() -> bool:
    return _env_bool("FAST_RECONNECT_ENABLED", _FAST_RECONNECT_ENABLED)


def _probe_interval() -> float:
    return _env_float("FAST_RECONNECT_PROBE_INTERVAL", _PROBE_INTERVAL)


def _intervals(is_cf: bool) -> tuple[float, float]:
    """(healthy_interval, min_degraded_interval) for the connection mode in effect now."""
    if is_cf:
        return (_env_float("FAST_RECONNECT_CF_HEALTHY_INTERVAL", _CF_HEALTHY_INTERVAL),
                _env_float("FAST_RECONNECT_CF_MIN_DEGRADED_INTERVAL", _CF_MIN_DEGRADED_INTERVAL))
    return (_env_float("FAST_RECONNECT_HEALTHY_INTERVAL", _HEALTHY_INTERVAL),
            _env_float("FAST_RECONNECT_MIN_DEGRADED_INTERVAL", _MIN_DEGRADED_INTERVAL))


def _auth_backoff_bounds() -> tuple[float, float]:
    return (_env_float("AUTH_FAILURE_BACKOFF_START", _AUTH_FAILURE_BACKOFF_START),
            _env_float("AUTH_FAILURE_BACKOFF_MAX", _AUTH_FAILURE_BACKOFF_MAX))


# ── Connection Lifecycle State Machine (Phase 1: F-01, F-10, F-11) ────────────

#: The connection lifecycle state machine is the shared ConnectionState enum
#: (IDLE → CONNECTING → CONNECTED ⇄ DEGRADED; → DISCONNECTING → CLOSED /
#: CLOSE_UNKNOWN; any → QUARANTINED). This alias keeps the old name importable.
ConnectionLifecycleState = ConnectionState


# ── Authorization loss (v3.1.10) ─────────────────────────────────────────────

#: Wait after a reconnect finds the account no longer authorized, doubling per
#: consecutive loss up to the cap (seconds): 10 min → 20 min → 30 min, then
#: every 30 min. Long, and NOT env-configurable, on purpose — reconnecting
#: harder cannot fix a revoked session, so the wait's only job is to stop
#: hammering Telegram (and the battery / log file on Termux) until a human
#: re-logs in.
_AUTH_FAILURE_BACKOFF_START: float = _env_float("AUTH_FAILURE_BACKOFF_START", 600.0)
_AUTH_FAILURE_BACKOFF_MAX: float = _env_float("AUTH_FAILURE_BACKOFF_MAX", 1800.0)

#: A reconnect connected fine, but the session is no longer authorized.
#: One type (core/exceptions.py) shared with the ConnectionManager; a RuntimeError
#: subclass, not one of tenacity's retry types, so `_attempt_connect()`'s @retry
#: never retries it and run() answers it with the recovery hook / escalating wait.
_AuthorizationLost = AuthorizationLostError


# ── Error Classification (Phase 3: F-02, F-11) ────────────────────────────────

class FailureClass(Enum):
    """
    Explicit failure classification for precise recovery rules.

    Phase 3 (F-02): Separate RPC failure, transport loss, authorization failure, and rate limiting.
    Each class has a distinct recovery rule — no blanket "5 failures = rebuild".
    """
    RPC_REQUEST_FAILED = auto()           # Telegram RPC error response (not transport death)
    TRANSPORT_LOST = auto()               # Confirmed transport closure (socket gone)
    TRANSPORT_CLOSE_UNKNOWN = auto()      # Disconnect timeout/error/cancellation — closure unconfirmed
    AUTH_KEY_DUPLICATED = auto()          # AuthKeyDuplicatedError (406) — overlapping connections
    AUTH_KEY_REVOKED_OR_UNREGISTERED = auto()  # SESSION_REVOKED, AUTH_KEY_UNREGISTERED — key dead
    FLOOD_WAIT = auto()                   # FloodWait / rate limit — respect server wait
    UNKNOWN_FAILURE = auto()              # Unclassified — preserve context, don't assume transport death


def classify_exception(exc: BaseException) -> FailureClass:
    """
    Classify an exception into a FailureClass for precise recovery.

    Phase 3 (F-02): Each error class gets distinct handling.
    - RPC timeout/error → RPC_REQUEST_FAILED (retry on existing client, no second client)
    - Transport closure → TRANSPORT_LOST (manager handles controlled reconnect)
    - Disconnect uncertainty → TRANSPORT_CLOSE_UNKNOWN (block same-key reconnect)
    - AuthKeyDuplicated → AUTH_KEY_DUPLICATED (quarantine, never auto-retry same key)
    - Revoked/Unregistered → AUTH_KEY_REVOKED_OR_UNREGISTERED (quarantine, require re-login)
    - FloodWait → FLOOD_WAIT (honor server wait, no rebuild)
    - Everything else → UNKNOWN_FAILURE (preserve context)
    """
    from telethon import errors as tl_errors

    # Check specific Telethon error types first
    if isinstance(exc, tl_errors.AuthKeyDuplicatedError):
        return FailureClass.AUTH_KEY_DUPLICATED

    if isinstance(exc, (tl_errors.SessionRevokedError, tl_errors.AuthKeyUnregisteredError)):
        return FailureClass.AUTH_KEY_REVOKED_OR_UNREGISTERED

    if isinstance(exc, (tl_errors.UserDeactivatedError, tl_errors.UserDeactivatedBanError, tl_errors.PhoneNumberBannedError)):
        return FailureClass.AUTH_KEY_REVOKED_OR_UNREGISTERED  # Treat as key dead

    if isinstance(exc, tl_errors.FloodError):
        return FailureClass.FLOOD_WAIT

    if isinstance(exc, tl_errors.AuthKeyError):
        # Other AuthKeyError subtypes
        return FailureClass.AUTH_KEY_REVOKED_OR_UNREGISTERED

    # A timeout does NOT prove transport death. NOTE: on Python >= 3.11
    # asyncio.TimeoutError is TimeoutError, a subclass of OSError, so this check
    # MUST come before the OSError check below or it is unreachable.
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return FailureClass.RPC_REQUEST_FAILED

    # Transport/connection errors
    if isinstance(exc, (ConnectionError, OSError)):
        # Could be transport loss or transient — need more context
        # If we know socket is gone, TRANSPORT_LOST; otherwise UNKNOWN
        return FailureClass.TRANSPORT_LOST

    if isinstance(exc, asyncio.IncompleteReadError):
        # EOF mid-frame = transport dropped
        return FailureClass.TRANSPORT_LOST

    if isinstance(exc, tl_errors.PersistentTimestampOutdatedError):
        return FailureClass.RPC_REQUEST_FAILED  # Session issue, not transport

    # Generic fallback
    return FailureClass.UNKNOWN_FAILURE


# ── Network State Detection ──────────────────────────────────────────────────

class NetworkState(Enum):
    """Current state of network connectivity."""
    ONLINE = auto()        # Everything works
    NO_INTERNET = auto()   # No internet at all
    TELEGRAM_DOWN = auto() # Internet works but Telegram unreachable
    UNKNOWN = auto()       # Couldn't determine


def _dns_check_host(conn: ConnectionSettings | None, probe_host: str | None) -> str | None:
    """Which hostname the DNS step should resolve (None = skip the DNS step).

    Direct mode keeps the classic "can we resolve a well-known name" test. In
    socks5/cf modes the question is whether the route THIS client uses is
    reachable: resolving google.com says nothing about that (it is often
    blocked/poisoned exactly where these modes are needed) and used to push the
    reconnector into long NO_INTERNET backoffs while the proxy/Worker worked.
    There the endpoint's own name is resolved; an IP literal needs no DNS.
    """
    if conn is not None and (conn.is_cf() or conn.is_socks5()):
        if not probe_host:
            return None
        try:
            ipaddress.ip_address(probe_host)
            return None
        except ValueError:
            return probe_host
    return "google.com"


async def detect_network_state(
    conn: ConnectionSettings | None = None,
    dc_id: int = 2,
    timeout: float = 3.0,
    direct_host: str | None = None,
) -> NetworkState:
    """
    Detect current network state by testing DNS resolution + the endpoint
    the current connection mode actually dials.

    Strategy:
    1. Resolve a hostname (google.com in direct mode; the Worker/proxy host in
       cf/socks5 mode — see _dns_check_host)
    2. If DNS fails → NO_INTERNET
    3. If DNS succeeds, try the mode's endpoint (TCP connect)
    4. If that fails → TELEGRAM_DOWN
    5. If both succeed → ONLINE

    *conn* (the system-wide ConnectionSettings) selects the endpoint via
    connection_selector.probe_host_port(); None → direct mode's Telegram DC IP
    (the pre-3.2.7 behavior). *direct_host* optionally names the DC the client
    is really connected to (``client.session.server_address``).

    Returns:
        NetworkState enum value
    """
    host, port = _probe_target(conn, dc_id, direct_host)

    # Step 1: DNS test — use get_running_loop() (Python 3.10+ safe)
    dns_host = _dns_check_host(conn, host)
    if dns_host:
        try:
            loop = asyncio.get_running_loop()
            await asyncio.wait_for(
                loop.getaddrinfo(dns_host, 443, family=socket.AF_INET),
                timeout=timeout,
            )
        except (TimeoutError, socket.gaierror, OSError):
            return NetworkState.NO_INTERNET
        except Exception:
            return NetworkState.UNKNOWN

    # Step 2: endpoint test (lightweight TCP connect) — target depends on the
    # connection mode. A mode whose target cannot be resolved yields host None:
    # UNKNOWN, not an outage, so the reconnector doesn't spin on a config problem.
    if host is None:
        return NetworkState.UNKNOWN

    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=timeout,
        )
        writer.close()
        await writer.wait_closed()
        return NetworkState.ONLINE
    except (TimeoutError, OSError, ConnectionRefusedError):
        return NetworkState.TELEGRAM_DOWN
    except Exception:
        return NetworkState.UNKNOWN


def _probe_target(
    conn: ConnectionSettings | None, dc_id: int = 2, direct_host: str | None = None
) -> tuple[str | None, int]:
    """
    Resolve the probe (host, port) for *conn* without ever raising.

    Direct → the DC the client is connected to (*direct_host*) or DC2's IP;
    socks5 → the proxy; cf → the WebSocket endpoint the client actually dials.
    A mode that cannot be resolved (a selector error on a hand-mangled
    connection.json) yields (None, 0) — callers treat None as "can't
    classify" rather than as an outage.
    """
    from Userbot.core.connection_selector import probe_host_port

    try:
        if direct_host:
            return probe_host_port(conn, dc_id, direct_host)
        return probe_host_port(conn, dc_id)
    except Exception:
        return (None, 0)


async def _cheap_probe_online(
    conn: ConnectionSettings | None = None,
    dc_id: int = 2,
    timeout: float = 3.0,
    direct_host: str | None = None,
) -> bool:
    """
    v3.1.1 — Cheap connectivity probe used only inside interruptible backoff
    waits, to detect restoration early.

    Deliberately a raw TCP connect to the same endpoint `detect_network_state()`
    uses for its second step — NOT a Telegram API call (no MTProto handshake,
    no GetStateRequest), so repeating it every `_PROBE_INTERVAL` seconds
    during an outage carries zero FloodWait risk. Skips the DNS-lookup step
    `detect_network_state()` does, since here we only need a binary
    online/offline signal, not which failure category —
    `_recover_connection()`'s next full cycle will re-classify NO_INTERNET
    vs TELEGRAM_DOWN properly once backoff exits.

    v3.2.7: *conn* selects the probe target exactly as in
    detect_network_state(); None → direct mode (pre-3.2.7 behavior).
    An unresolvable mode returns False — during backoff that is the
    safe answer (keep waiting), and the next full cycle surfaces why.

    v3.2.15 (Phase 3): Added dc_id parameter for CF mode dynamic probe target.

    Returns:
        True if the TCP connect succeeded, False otherwise.
    """
    host, port = _probe_target(conn, dc_id, direct_host)
    if host is None:
        return False
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=timeout,
        )
        writer.close()
        await writer.wait_closed()
        return True
    except Exception:
        return False


# v3.1.9: module-level logger used only by the @retry decorator's
# `before_sleep_log` below. That decorator is evaluated at class-
# definition time, before any AccountReconnector instance (and
# therefore any self._log) exists, so it needs its own logger created
# through this project's factory rather than the raw loguru `logger`
# singleton this file used to import for that purpose.
_tenacity_retry_log = get_logger(__name__)

_BASE_RETRY_WAIT = wait_exponential(multiplier=2, min=2, max=60)


def _wait_with_flood(retry_state) -> float:
    """Exponential backoff, but never shorter than the server's FloodWait."""
    base = _BASE_RETRY_WAIT(retry_state)
    outcome = retry_state.outcome
    exc = outcome.exception() if outcome is not None and outcome.failed else None
    if isinstance(exc, errors.FloodError):
        try:
            return max(base, min(float(flood_seconds(exc)) + 1.0, 300.0))
        except Exception:
            return base
    return base


# ── AccountReconnector ───────────────────────────────────────────────────────

class AccountReconnector:
    """
    Per-account reconnection manager with tenacity-powered retry.

    Uses a continuous loop that:
    1. Checks if client is connected
    2. If not, detects network state
    3. Applies exponential backoff based on failure type
    4. Rebuilds client when internet is available
    5. RE-REGISTERS handlers on new client (CRITICAL)
    6. Logs connection-state transitions for this account

    The actual reconnect logic uses @retry decorator from tenacity
    for automatic exponential backoff with smart exception handling.

    v3.1.1 additionally runs a lightweight background watcher
    (`_watch_disconnected`) that awaits Telethon's own `client.disconnected`
    Future so drops are noticed the instant they happen rather than on the
    next scheduled poll, and races that signal (plus a cheap TCP probe
    during backoff waits) against the existing timers so restoration is
    noticed within `_PROBE_INTERVAL` seconds instead of up to the full
    backoff ceiling. See the module docstring's "v3.1.1" section for the
    full design rationale.

    Usage:
        reconnector = AccountReconnector(account_client, loader)
        await reconnector.run()  # blocks until cancelled
    """

    def __init__(
        self,
        account_client: AccountClient,
        loader: AccountLoader,
        conn: ConnectionSettings | None = None,
        recovery_hook: RecoveryHook | None = None,
        health_monitor: "HealthMonitor | None" = None,
    ) -> None:
        self._ac = account_client
        self._loader = loader
        self._cfg = account_client.cfg
        # v3.2.7: system-wide connection mode — decides which endpoint the
        # cheap probes dial (see detect_network_state/_cheap_probe_online).
        # None → direct: pre-3.2.7 behavior for every existing construction
        # site; composition_root passes the real settings.
        self._conn: ConnectionSettings | None = conn
        # v3.2.15 (Phase 3): DC ID for CF mode dynamic probe target
        self._dc_id: int = 2
        self._running = False
        # v3.2.2 (B-26): the `_last_state` attribute was written on every
        # recovery cycle and never read by anything. The detected state is
        # already logged directly ("Network state detected: %s"), which is
        # where a diagnostic reader actually looks. Removed.
        self._consecutive_failures = 0
        # Set by stop(): wakes every interruptible wait so shutdown is not
        # delayed by a long backoff/auth-loss sleep.
        self._stop_event: asyncio.Event = asyncio.Event()
        # False while the module handlers could not be re-attached to the current
        # client (see _reattach_handlers); the next healthy check retries.
        self._handlers_ok: bool = True

        # Phase 2 (F-04): Connection manager for lifecycle
        self._connection_manager = get_connection_manager()

        # v3.1.10: consecutive reconnects that found the account unauthorized;
        # drives the escalating wait in run(). Reset on a successful reconnect.
        self._auth_failures = 0
        # Track whether we've already logged the initial auth loss (to avoid log spam)
        self._auth_loss_logged: bool = False

        # v3.1.1: guards against a concurrent second call to
        # _recover_connection() while one is already in flight. Not fixing
        # an observed bug today (see module docstring) — defense-in-depth
        # now that a second signal source (the disconnect watcher) exists
        # alongside the main loop.
        self._recovering: bool = False

        # v3.1.1: set the instant client.disconnected resolves; consumed by
        # _interruptible_healthy_wait() to interrupt the healthy-interval
        # sleep immediately instead of waiting out the full interval.
        self._disconnect_event: asyncio.Event = asyncio.Event()
        self._disconnect_watch_task: asyncio.Task | None = None

        # Recovery hook for session rotation (ADR-3, Phase 1)
        self._recovery_hook: RecoveryHook | None = recovery_hook

        # HealthMonitor for writing health.json updates
        self._health_monitor: "HealthMonitor | None" = health_monitor

        # Phase 1 (F-01, F-10, F-11): Connection lifecycle state tracking
        # This enables fail-closed behavior: we never drop the old Client reference
        # until close is confirmed, and we block same-key reconnect while in
        # DISCONNECTING or CLOSE_UNKNOWN states.
        self._lifecycle_state: ConnectionLifecycleState = ConnectionLifecycleState.IDLE
        self._lifecycle_lock: asyncio.Lock = asyncio.Lock()  # Serialize lifecycle transitions for this account
        self._pending_close_task: asyncio.Task | None = None  # Track in-flight disconnect

        # Phase 3 (F-02, F-11): Failure classification and retry tracking
        # Separate counters for RPC failures vs transport failures
        self._rpc_failures: int = 0
        self._transport_failures: int = 0
        self._last_failure_class: FailureClass | None = None
        self._last_failure_time: float = 0.0

        # v3.1.9: use the project's logger factory instead of a raw
        # loguru `logger.bind()` call — see the module docstring's
        # "v3.1.9" section for why the old form silently never reached
        # any log file. Account attribution for the per-account file
        # filter comes from `logger.contextualize(account=...)`,
        # entered around run() below (and, more broadly, around
        # composition_root.start_account()) — not from this name — so
        # it stays correct regardless of what this string contains.
        self._log = get_logger(f"reconnector.account{self._cfg.index}")

    @property
    def client(self):
        """The account's current client (public read access for collaborators such as SessionRotator)."""
        return self._ac.client

    def _notify(self, connected: bool) -> None:
        """Log a connection-state transition for this account."""
        self._log.info("Connection state changed: connected=%s", connected)

    def _direct_host(self) -> str | None:
        """The DC address the current client is really connected to, or None if unknown."""
        host = getattr(getattr(self._ac.client, "session", None), "server_address", None)
        return host if isinstance(host, str) and host else None

    def _probe_kwargs(self) -> dict:
        """Extra probe arguments — only passed when known, so the plain call shape is unchanged otherwise."""
        host = self._direct_host()
        return {"direct_host": host} if host else {}

    async def _sleep(self, seconds: float) -> None:
        """asyncio.sleep() that ends early when stop() is called.

        Exceptions from the sleep itself (including cancellation) propagate unchanged.
        """
        sleep_task = asyncio.ensure_future(asyncio.sleep(seconds))
        stop_task = asyncio.ensure_future(self._stop_event.wait())
        try:
            done, _pending = await asyncio.wait({sleep_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (sleep_task, stop_task):
                if not t.done():
                    t.cancel()
            await asyncio.gather(sleep_task, stop_task, return_exceptions=True)
        if sleep_task in done:
            sleep_task.result()  # re-raise anything the sleep itself raised

    async def _try_recovery_hook(self, original_exc: BaseException, why: str):
        """Invoke the recovery hook (SessionRotator) once and report its verdict.

        Returns the RecoveryResult, or None when there is no hook or it raised.
        (This block used to be copied into run(), _handle_online() and
        _attempt_connect().)
        """
        if self._recovery_hook is None:
            return None
        self._log.info("%s — invoking recovery hook for failover", why)
        try:
            result = await self._recovery_hook(original_exc)
        except Exception as hook_exc:
            self._log.exception("Recovery hook raised: %s", hook_exc)
            return None
        if result == RecoveryResult.RECOVERED:
            self._log.info("Recovery hook succeeded — session rotated via failover")
        elif result == RecoveryResult.UNRECOVERABLE:
            self._log.error("Recovery hook reports unrecoverable — session dead")
        else:  # DEFER
            self._log.debug("Recovery hook deferred — letting backoff handle it")
        return result

    async def _reattach_handlers(self, client) -> bool:
        """Re-register all module handlers on *client*, retrying a few times.

        If this fails for good the client is connected but "deaf" (answers no
        commands); that must be loud and must be retried — the next healthy
        check calls this again while ``_handlers_ok`` is False.
        """
        attempts = 3
        for attempt in range(1, attempts + 1):
            try:
                self._loader.reattach(client)
                self._handlers_ok = True
                return True
            except Exception as exc:
                self._log.error("Re-attaching module handlers failed (attempt %d/%d): %s", attempt, attempts, exc)
                if attempt < attempts:
                    await asyncio.sleep(1.0 * attempt)
        self._handlers_ok = False
        self._log.critical(
            "Could not re-attach module handlers — the account is connected but will NOT answer "
            "commands until this succeeds (retrying on every health check)."
        )
        return False

    async def run(self) -> None:
        """
        Main reconnect loop. Runs until cancelled.

        This is typically started as an async task by the composition root:
            asyncio.create_task(reconnector.run())

        v3.1.9: the entire body runs inside
        `logger.contextualize(account=self._cfg.index)` so every log
        record emitted anywhere in this call tree — including from
        `_attempt_connect()`'s tenacity retry callback and anything a
        reattached module logs during recovery — carries the exact
        account index, and `add_account_handler()`'s per-account file
        filter can match on it precisely instead of guessing from a
        name string.
        """
        self._running = True
        self._stop_event.clear()
        # Signal reconnector running to HealthMonitor (update() never raises)
        if self._health_monitor:
            await self._health_monitor.set_reconnector_state(0, True)

        with _loguru_core.contextualize(account=self._cfg.index):
            self._log.info("Reconnector started.")
            self._log.debug("Reconnector.run() started for account %d", self._cfg.index)

            # If a client already exists (composition_root connects the initial
            # client before starting the reconnector), start watching it for an
            # instant disconnect signal right away.
            if self._ac.client is not None:
                self._log.debug("Starting disconnect watcher for account %d", self._cfg.index)
                self._start_disconnect_watcher(self._ac.client)
            else:
                self._log.debug("Client is None for account %d", self._cfg.index)

            self._log.debug("Entering while loop for account %d", self._cfg.index)
            while self._running:
                self._log.debug("Calling _reconnect_cycle() for account %d", self._cfg.index)
                try:
                    await self._reconnect_cycle()
                    self._log.debug("_reconnect_cycle() returned for account %d", self._cfg.index)
                    # Update health monitor periodically with current state
                    if self._health_monitor:
                        await self._health_monitor.set_reconnector_state(self._consecutive_failures, True)
                except asyncio.CancelledError:
                    self._log.info("Reconnector cancelled.")
                    break
                except _AuthorizationLost as exc:
                    # A dead session is not a transient error: ask the recovery hook
                    # (failover to the standby) for ALL auth-loss kinds — the hook
                    # classifies (e.g. BANNED → UNRECOVERABLE). Otherwise wait with an
                    # escalating backoff instead of falling into the catch-all's flat
                    # 5 s retry; we do NOT dial again meanwhile (the session is known
                    # dead and dialing only adds AuthKeyDuplicatedError on top).
                    # First occurrence logs at ERROR, re-checks at DEBUG (no log spam).
                    original = exc.__cause__ if exc.__cause__ else exc
                    result = await self._try_recovery_hook(
                        original, f"Authorization lost (kind={type(exc.__cause__).__name__ if exc.__cause__ else 'UNKNOWN'})"
                    )
                    if result == RecoveryResult.RECOVERED:
                        # The hook already updated the AccountClient's session string:
                        # reset auth failure counters and run the next cycle.
                        self._auth_failures = 0
                        self._auth_loss_logged = False
                        self._lifecycle_state = ConnectionLifecycleState.IDLE
                        if self._health_monitor:
                            await self._health_monitor.update()
                        continue

                    self._auth_failures += 1
                    backoff_start, backoff_max = _auth_backoff_bounds()
                    delay = min(backoff_start * 2 ** (self._auth_failures - 1), backoff_max)
                    if not self._auth_loss_logged:
                        self._log.error(
                            "%s Re-checking in %d min (attempt %d) — or restart "
                            "the bot after re-login to pick it up immediately.",
                            exc, int(delay // 60), self._auth_failures,
                        )
                        self._auth_loss_logged = True
                    else:
                        self._log.debug(
                            "Auth loss re-check in %d min (attempt %d) — session "
                            "still unauthorized, not attempting reconnect.",
                            int(delay // 60), self._auth_failures,
                        )
                    try:
                        await self._sleep(delay)
                    except asyncio.CancelledError:
                        self._log.info("Reconnector cancelled.")
                        break
                except Exception as exc:
                    self._log.exception("Reconnector cycle error: %s", exc)
                    await self._sleep(5)

            self._cancel_disconnect_watcher()
            self._log.info("Reconnector stopped.")
            # Signal reconnector stopped to HealthMonitor
            if self._health_monitor:
                await self._health_monitor.set_reconnector_state(self._consecutive_failures, False)

    async def stop(self) -> None:
        """Signal the reconnect loop to stop and clean up resources."""
        self._running = False
        self._stop_event.set()  # wake any backoff/auth-loss wait immediately

        # Cancel disconnect watcher
        self._cancel_disconnect_watcher()

        # Cancel any pending close task (Phase 1 F-10)
        if self._pending_close_task and not self._pending_close_task.done():
            self._pending_close_task.cancel()
            try:
                await self._pending_close_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            self._pending_close_task = None

        # Signal reconnector stopped to HealthMonitor
        if self._health_monitor:
            await self._health_monitor.set_reconnector_state(self._consecutive_failures, False)

    def is_connected(self) -> bool:
        """Check if the client is currently connected."""
        client = self._ac.client
        return client is not None and client.is_connected()

    # ── v3.1.1: instant disconnect watcher ──────────────────────────────────

    def _start_disconnect_watcher(self, client: TelegramClient) -> None:
        """
        (Re)start the background task that watches `client.disconnected`.

        Called once at reconnector startup (for the initial client) and
        again every time `_attempt_connect()` builds a fresh client, so the
        watcher always tracks the *current* client instance. Clears
        `_disconnect_event` before starting so a stale signal from a
        previous (now-replaced) client can never leak into the new watch
        period — the event is otherwise never cleared elsewhere, which
        avoids a race where a genuine pending disconnect signal could be
        wiped out by a wait loop that clears-then-waits (see module
        docstring for why this ordering matters).
        """
        self._cancel_disconnect_watcher()
        self._disconnect_event.clear()
        self._disconnect_watch_task = asyncio.create_task(
            self._watch_disconnected(client),
            name=f"reconnect_watch_a{self._cfg.index}",
        )

    def _cancel_disconnect_watcher(self) -> None:
        """Cancel and clear the current disconnect-watch task, if any."""
        task = self._disconnect_watch_task
        if task is not None and not task.done():
            task.cancel()
        self._disconnect_watch_task = None

    async def _watch_disconnected(self, client: TelegramClient) -> None:
        """
        Await Telethon's own `client.disconnected` Future.

        This resolves the instant the sender detects the socket is gone —
        no polling, no timeout, genuinely event-driven. Telethon's docs
        show it can resolve with an exception (e.g. OSError) as well as
        cleanly; either way, a resolution means "this client is no longer
        connected", which is all `_disconnect_event` needs to communicate.
        """
        if not _fast_reconnect_enabled():
            return
        try:
            await client.disconnected
        except asyncio.CancelledError:
            return
        except Exception:
            # Any resolution (clean or exceptional) of client.disconnected
            # means the same thing here: the client is no longer connected.
            pass
        self._disconnect_event.set()

    async def _interruptible_healthy_wait(self) -> None:
        """
        v3.1.1 — Wait healthy interval seconds, but wake immediately if
        `_disconnect_event` fires in the meantime.

        v3.2.9: Uses CF-specific interval when in Cloudflare mode (default 10s
        vs 30s for direct/socks5) to detect WebSocket drops faster.

        Falls back to a plain `asyncio.sleep(interval)` when
        `FAST_RECONNECT_ENABLED` is false.
        """
        healthy_interval, _min_degraded = _intervals(self._conn is not None and self._conn.is_cf())

        if not _fast_reconnect_enabled():
            await asyncio.sleep(healthy_interval)
            return

        sleep_task = asyncio.ensure_future(asyncio.sleep(healthy_interval))
        event_task = asyncio.ensure_future(self._disconnect_event.wait())
        stop_task = asyncio.ensure_future(self._stop_event.wait())
        try:
            done, _pending = await asyncio.wait(
                {sleep_task, event_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for t in (sleep_task, event_task, stop_task):
                if not t.done():
                    t.cancel()
            # Swallow cancellation of whichever task didn't win the race.
            await asyncio.gather(sleep_task, event_task, stop_task, return_exceptions=True)

        if event_task in done:
            self._log.info(
                "Instant disconnect signal received — "
                "skipping remainder of healthy-interval wait."
            )

    async def _interruptible_backoff(self, backoff_seconds: float) -> None:
        """
        v3.1.1 — Wait up to `backoff_seconds`, same ceiling as before, but
        wake early the moment a cheap background probe reports connectivity
        is back.

        This never waits *longer* than the original fixed sleep would have
        — it only ever shortens it — so behavior during a genuinely
        prolonged outage (probe keeps failing) is unchanged from v3.1.0.
        Falls back to a plain `asyncio.sleep(backoff_seconds)` when
        `FAST_RECONNECT_ENABLED` is false, or when the backoff itself is
        already shorter than one probe interval (nothing to gain by
        probing).

        Args:
            backoff_seconds: The full backoff duration computed by the
                caller (_handle_no_internet / _handle_telegram_down / the
                RetryError fallback in _handle_online) — unchanged formulas.
        """
        probe_interval = _probe_interval()
        if not _fast_reconnect_enabled() or backoff_seconds <= probe_interval:
            await asyncio.sleep(backoff_seconds)
            return

        elapsed = 0.0
        while elapsed < backoff_seconds:
            step = min(probe_interval, backoff_seconds - elapsed)
            await asyncio.sleep(step)
            elapsed += step
            if elapsed >= backoff_seconds or self._stop_event.is_set():
                return
            if await _cheap_probe_online(self._conn, self._dc_id, **self._probe_kwargs()):
                self._log.info(
                    "Connectivity probe succeeded during backoff — waking "
                    "early (%.1fs of %.1fs skipped).",
                    backoff_seconds - elapsed, backoff_seconds,
                )
                return

    async def _reconnect_cycle(self) -> None:
        """
        Single iteration of the reconnect loop.

        Phase 3 (F-02, F-11): Failure classification drives recovery decisions.
        - RPC_REQUEST_FAILED: retry on existing client, no second client
        - TRANSPORT_LOST: manager handles controlled reconnect
        - TRANSPORT_CLOSE_UNKNOWN: block same-key reconnect
        - AUTH_KEY_DUPLICATED: quarantine, never auto-retry
        - AUTH_KEY_REVOKED_OR_UNREGISTERED: quarantine, require re-login
        - FLOOD_WAIT: honor server wait, no rebuild
        - UNKNOWN_FAILURE: preserve context, don't assume transport death

        Steps:
        1. Check if client exists and is connected
        2. If connected, verify with a lightweight API call
        3. Classify failure and apply appropriate recovery rule
        4. Apply adaptive backoff delay before next cycle
        """
        client = self._ac.client

        # Step 1: Check basic connection
        if client is None or not client.is_connected():
            self._log.warning("Client disconnected — triggering recovery.")
            await self._recover_connection()
            return

        # Step 2: Verify connection with lightweight API call
        try:
            await asyncio.wait_for(client(GetStateRequest()), timeout=10.0)

            # Handlers that could not be re-attached after the last reconnect are retried here
            if not self._handlers_ok:
                await self._reattach_handlers(client)

            # Connection is healthy — reset failure counters, use long interval
            self._consecutive_failures = 0
            self._rpc_failures = 0
            self._transport_failures = 0
            await self._interruptible_healthy_wait()
            return

        except Exception as exc:
            # Phase 3 (F-02): Classify the failure
            failure_class = classify_exception(exc)
            self._last_failure_class = failure_class
            self._last_failure_time = time.monotonic()

            self._log.warning(
                "Verification failed: class=%s, exc=%s",
                failure_class.name, exc
            )

            # Phase 3 (F-02): Apply recovery rule per failure class
            if failure_class == FailureClass.FLOOD_WAIT:
                # Honor server wait exactly — no rebuild, no counter increment
                if isinstance(exc, errors.FloodError):
                    wait = flood_seconds(exc)
                    self._log.warning("FloodWait %ss — waiting (no rebuild).", wait)
                    await self._sleep(wait + 5)
                return

            if failure_class == FailureClass.AUTH_KEY_DUPLICATED:
                # Quarantine this key — never auto-retry same key
                self._log.error("AUTH_KEY_DUPLICATED — quarantining authorization key")
                await self._quarantine_current("AUTH_KEY_DUPLICATED")
                self._lifecycle_state = ConnectionLifecycleState.QUARANTINED
                self._notify(connected=False)
                raise _AuthorizationLost(f"Authorization key duplicated (quarantined): {exc}") from exc

            if failure_class == FailureClass.AUTH_KEY_REVOKED_OR_UNREGISTERED:
                # Key is dead — quarantine and require explicit re-login
                self._log.error("Authorization key revoked/unregistered — quarantining")
                await self._quarantine_current("REVOKED_OR_UNREGISTERED")
                self._lifecycle_state = ConnectionLifecycleState.QUARANTINED
                self._notify(connected=False)
                raise _AuthorizationLost(f"Authorization key revoked (quarantined): {exc}") from exc

            if failure_class == FailureClass.TRANSPORT_LOST:
                # Confirmed transport loss — increment transport counter
                self._transport_failures += 1
                self._consecutive_failures += 1
                self._log.warning("Transport lost confirmed (transport_failures=%d)", self._transport_failures)

            elif failure_class == FailureClass.RPC_REQUEST_FAILED:
                # RPC timeout/error — does NOT prove transport death
                # Retry on existing client within bounded limits
                self._rpc_failures += 1
                self._consecutive_failures += 1
                self._log.warning("RPC request failed (rpc_failures=%d) — retry on existing client", self._rpc_failures)

                # Phase 3 (F-02): Don't auto-rebuild after 5 RPC failures if transport still open
                # Only trigger recovery if transport also shows signs of loss
                if self._rpc_failures >= 5 and self._transport_failures == 0:
                    self._log.warning(
                        "5+ RPC failures but transport appears open — marking DEGRADED, "
                        "NOT triggering rebuild. Reconnector will continue monitoring."
                    )
                    # Mark connection as degraded but don't trigger recovery
                    await self._interruptible_healthy_wait()  # never spin
                    return

            elif failure_class == FailureClass.TRANSPORT_CLOSE_UNKNOWN:
                # Disconnect uncertainty — block same-key reconnect
                self._log.warning("Transport close unknown — blocking same-key reconnect")
                self._lifecycle_state = ConnectionLifecycleState.CLOSE_UNKNOWN
                self._notify(connected=False)
                return

            else:  # UNKNOWN_FAILURE
                # Preserve context, don't assume transport death
                self._consecutive_failures += 1
                self._log.warning("Unknown failure class — preserving context, not assuming transport death")

        # Step 3: Decide recovery action based on classified failures
        # Only trigger recovery for confirmed transport loss or mixed signals
        should_recover = (
            self._transport_failures >= 1 or  # Confirmed transport loss (also covers mixed RPC+transport signals)
            self._consecutive_failures >= 3  # Fallback: too many failures
        )

        if should_recover:
            self._log.warning(
                "Triggering recovery (transport_failures=%d, rpc_failures=%d, consecutive=%d)",
                self._transport_failures, self._rpc_failures, self._consecutive_failures
            )
            await self._recover_connection()
        else:
            # Minor issue — adaptive shorter interval
            healthy_interval, min_degraded = _intervals(self._conn is not None and self._conn.is_cf())

            interval = max(
                min_degraded,
                healthy_interval / (self._consecutive_failures + 1),
            )
            self._log.debug("Minor issue — re-checking in %.1fs.", interval)
            await self._sleep(interval)

    async def _recover_connection(self) -> None:
        """
        Recover from a connection failure.

        Strategy:
        1. Detect network state (DNS + Telegram endpoint test)
        2. If no internet, wait with exponential backoff
        3. If internet available but Telegram down, wait longer
        4. If all good, rebuild client with tenacity retry
        5. RE-REGISTER handlers on new client (CRITICAL)
        6. Log the connection-state transition

        On successful recovery _consecutive_failures is reset to zero inside
        _attempt_connect().  On any non-success path the counter continues
        to grow so that backoff naturally lengthens — but it is capped at
        the formula maxima to avoid runaway values.

        v3.1.1: guarded by `_recovering` so a second, concurrent call (e.g.
        from a future direct-trigger use of the disconnect watcher) can't
        race this one — see module docstring. Under the current call
        pattern (always sequential, from within `_reconnect_cycle()`'s own
        loop iteration) this guard should never actually trigger; it logs
        at debug level if it ever does.
        """
        if self._recovering:
            self._log.debug(
                "Recovery already in progress — skipping duplicate trigger."
            )
            return

        self._recovering = True
        try:
            self._log.info("Starting connection recovery...")

            # Detect network state (v3.2.7: probes honor the connection mode)
            state = await detect_network_state(self._conn, self._dc_id, **self._probe_kwargs())

            self._log.info("Network state detected: %s", state.name)

            if state == NetworkState.NO_INTERNET:
                await self._handle_no_internet()
            elif state == NetworkState.TELEGRAM_DOWN:
                await self._handle_telegram_down()
            elif state == NetworkState.ONLINE:
                await self._handle_online()
            else:  # UNKNOWN
                self._log.warning("Unknown network state — attempting reconnect.")
                await self._handle_online()
        finally:
            self._recovering = False

    async def _handle_no_internet(self) -> None:
        """Handle NO_INTERNET state — wait with exponential backoff."""
        # Phase 3 (F-02): Use transport failure counter for network backoff
        # Calculate backoff: 1s → 2s → 4s → 8s → ... → 300s max.
        backoff = min(2 ** min(self._transport_failures, 8), 300)

        self._log.warning(
            "No internet connection detected. Waiting %ss before retry...",
            backoff,
        )
        self._notify(connected=False)
        self._transport_failures += 1
        self._consecutive_failures += 1
        # v3.1.1: interruptible — wakes early the instant a probe succeeds,
        # never waits longer than `backoff` would have on its own.
        await self._interruptible_backoff(backoff)

    async def _handle_telegram_down(self) -> None:
        """Handle TELEGRAM_DOWN state — wait longer, Telegram is having issues."""
        backoff = min(60 + self._transport_failures * 30, 300)

        self._log.warning(
            "Internet works but Telegram is unreachable. "
            "Waiting %ss before retry...",
            backoff,
        )
        self._notify(connected=False)
        self._transport_failures += 1
        self._consecutive_failures += 1
        # v3.1.1: interruptible — see _handle_no_internet() above.
        await self._interruptible_backoff(backoff)

    async def _handle_online(self) -> None:
        """Handle ONLINE state — rebuild client with tenacity retry."""
        self._log.info("Internet available. Rebuilding client...")

        try:
            await self._rebuild_client_with_retry()
            # _attempt_connect() resets failure counters on success.
            if self._health_monitor:
                await self._health_monitor.update()
        except (RetryError, ConnectionError, OSError, asyncio.TimeoutError) as exc:
            self._log.error("All reconnect attempts failed: %s", exc)
            self._transport_failures += 1
            self._consecutive_failures += 1
            # Wait before next cycle
            # v3.1.1: interruptible — see _handle_no_internet() above.
            await self._interruptible_backoff(min(30 * self._consecutive_failures, 300))
        except _AuthorizationLost:
            # run() invokes the recovery hook and applies the escalating wait.
            raise
        except CloseUnknownError as exc:
            self._log.warning("Reconnect blocked: %s", exc)
            # A lifecycle block, not a network failure: no failure-counter increment.
            await self._interruptible_backoff(60.0)
        except KeyQuarantinedError as exc:
            self._log.error("Authorization key quarantined: %s", exc)
            # Handled by run()'s _AuthorizationLost path (recovery hook / escalating wait)
            raise _AuthorizationLost(str(exc)) from exc
        except RuntimeError as exc:
            # Plain RuntimeErrors from other sources (older code paths, test doubles):
            # route by message as before.
            error_msg = str(exc)
            if "CLOSE_UNKNOWN" in error_msg:
                self._log.warning("Reconnect blocked: %s", exc)
                await self._interruptible_backoff(60.0)
            elif "QUARANTINED" in error_msg:
                self._log.error("Authorization key quarantined: %s", exc)
                raise _AuthorizationLost(error_msg) from exc
            else:
                raise

    async def _rebuild_client_with_retry(self) -> None:
        """
        Orchestrate disconnect (once) then connect (with tenacity retry).

        Phase 2 (F-04): Delegates to SessionConnectionManager for lifecycle management.
        The manager enforces single-owner-per-auth-key and handles CLOSE_UNKNOWN/QUARANTINED.

        Phase 1 (F-01, F-10, F-11) logic moved to ConnectionManager:
        - Controlled disconnect with explicit result
        - CLOSE_UNKNOWN retains reference, blocks reconnect
        - QUARANTINED never auto-retries same key
        - SQLite wait only after confirmed close
        """
        session_str = self._ac.get_session_for_build()  # pure read; override is committed only on success
        file_session = not session_str or session_str == self._cfg.session_path
        if file_session:
            # Existing SQLite sessions can be serialized in memory solely to
            # identify their auth key. The new Client still opens the original
            # file path; no StringSession is persisted or substituted.
            current = self._ac.client
            if current is not None:
                try:
                    from telethon.sessions import StringSession
                    serialized = StringSession.save(current.session)
                    from Userbot.core.connection_manager import fingerprint_from_string_session
                    if fingerprint_from_string_session(serialized):
                        session_str = serialized
                    else:
                        raise ValueError("file session has no authorization key")
                except Exception as exc:
                    self._log.debug("File session has no usable auth-key fingerprint; legacy path: %s", exc)
                    await self._legacy_rebuild_client()
                    return
            else:
                await self._legacy_rebuild_client()
                return

        from Userbot.core.connection_manager import fingerprint_from_string_session
        fingerprint = fingerprint_from_string_session(session_str)
        if not fingerprint:
            self._log.warning("Could not compute fingerprint — using legacy reconnect path")
            await self._legacy_rebuild_client()
            return

        # C4: after a failover the OLD key's client must be closed first, otherwise it
        # stays connected (and keeps its handlers) next to the new one.
        old_fp = getattr(self._ac, "active_fingerprint", None)
        if old_fp and old_fp != fingerprint:
            try:
                await self._connection_manager.disconnect_active(self._cfg.index, old_fp)
            except Exception as exc:
                self._log.warning("Could not close previous key %s…: %s", old_fp[:16], exc)

        self._log.info("Reconnecting via ConnectionManager (fingerprint=%s)...", fingerprint[:16])

        try:
            new_client = await self._reconnect_with_backoff(session_str, file_session=file_session)
            self._ac.client = new_client
            self._ac.active_fingerprint = fingerprint
            self._ac.commit_session()

            # CF mode: the DC may have changed — keep the probe target current
            if self._conn is not None and self._conn.is_cf():
                try:
                    self._dc_id = await self._ac.get_user_dc_id()
                except Exception as exc:
                    self._log.warning("Failed to update DC ID: %s", exc)

            await self._reattach_handlers(new_client)
            self._start_disconnect_watcher(new_client)

            async with self._lifecycle_lock:
                self._lifecycle_state = ConnectionLifecycleState.CONNECTED
            self._consecutive_failures = 0
            self._rpc_failures = 0
            self._transport_failures = 0
            self._auth_failures = 0
            self._auth_loss_logged = False
            self._notify(connected=True)
            self._log.success("Reconnected and authorized successfully via ConnectionManager.")
            if self._health_monitor:
                await self._health_monitor.update()

        except errors.AuthKeyError as exc:
            self._notify(connected=False)
            raise _AuthorizationLost(f"[Account{self._cfg.index}] Authorization lost: {exc}") from exc
        except AuthorizationLostError as exc:
            # Typed signal: routes to the recovery hook in run() instead of the flat 5 s retry
            self._notify(connected=False)
            raise _AuthorizationLost(f"[Account{self._cfg.index}] {exc}") from exc
        except CloseUnknownError as exc:
            self._log.warning("Reconnect blocked by ConnectionManager: %s", exc)
            await self._interruptible_backoff(60.0)
        except KeyQuarantinedError as exc:
            self._log.error("Authorization key quarantined by ConnectionManager: %s", exc)
            raise _AuthorizationLost(str(exc)) from exc
        except DuplicateKeyError as exc:
            self._log.error("Duplicate connection blocked: %s", exc)
            raise _AuthorizationLost(f"Duplicate connection blocked: {exc}") from exc
        except RuntimeError as exc:
            # Plain RuntimeErrors (older code paths, test doubles): route by message as before.
            error_msg = str(exc)
            if "CLOSE_UNKNOWN" in error_msg:
                self._log.warning("Reconnect blocked by ConnectionManager: %s", exc)
                await self._interruptible_backoff(60.0)
            elif "QUARANTINED" in error_msg:
                self._log.error("Authorization key quarantined by ConnectionManager: %s", exc)
                raise _AuthorizationLost(error_msg) from exc
            elif "same authorization key" in error_msg or "duplicate" in error_msg.lower():
                self._log.error("Duplicate connection blocked: %s", exc)
                raise _AuthorizationLost(f"Duplicate connection blocked: {exc}") from exc
            else:
                raise

    async def _reconnect_with_backoff(self, session_str: str, *, file_session: bool = False):
        """reconnect_active() with bounded retry: transient errors back off (interruptibly),
        FloodWait honors the server's wait. Auth errors are NOT retried."""
        max_attempts = 5
        for attempt in range(1, max_attempts + 1):
            try:
                return await self._connection_manager.reconnect_active(
                    account_config=self._cfg,
                    connection_settings=self._conn,
                    session_string=session_str,
                    client_factory=(
                        (lambda: self._ac.create_client(self._cfg.session_path))
                        if file_session
                        else (lambda: self._ac.create_client(session_str))
                    ),
                )
            except errors.FloodError as exc:
                if attempt >= max_attempts:
                    raise
                wait = min(flood_seconds(exc) + 1, 300)
                self._log.warning("FloodWait %ss during reconnect (attempt %d/%d)", wait, attempt, max_attempts)
                await self._sleep(wait)
            except (ConnectionError, OSError, asyncio.TimeoutError, sqlite3.OperationalError,
                    asyncio.IncompleteReadError) as exc:
                if attempt >= max_attempts:
                    raise
                delay = min(2 * 2 ** (attempt - 1), 60)
                self._log.warning("Reconnect attempt %d/%d failed (%s: %s) — retrying in %ss",
                                  attempt, max_attempts, type(exc).__name__, exc, delay)
                await self._interruptible_backoff(delay)

    async def _quarantine_current(self, reason: str) -> None:
        """Tell ConnectionManager the current key is dead (closes it, blocks auto-retry)."""
        fp = getattr(self._ac, "active_fingerprint", None)
        if not fp:
            return
        try:
            await self._connection_manager.quarantine(self._cfg.index, fp, reason)
        except Exception as exc:
            self._log.warning("Could not quarantine key %s…: %s", fp[:16], exc)

    async def _legacy_rebuild_client(self) -> None:
        """
        Legacy rebuild path for file sessions or when fingerprint unavailable.
        Kept for backward compatibility during transition.
        """
        # Use the old logic but with Phase 1 lifecycle tracking
        async with self._lifecycle_lock:
            old_client = self._ac.client

            if old_client is None:
                self._lifecycle_state = ConnectionLifecycleState.IDLE
                self._log.debug("No existing client — starting fresh connection")
                await self._attempt_connect()
                return

            self._lifecycle_state = ConnectionLifecycleState.DISCONNECTING
            self._log.info("Initiating controlled disconnect (state=DISCONNECTING)")

            self._pending_close_task = asyncio.create_task(
                self._controlled_disconnect(old_client),
                name=f"disconnect_a{self._cfg.index}"
            )

            try:
                close_result = await self._pending_close_task
            finally:
                self._pending_close_task = None

            if close_result == "confirmed":
                self._lifecycle_state = ConnectionLifecycleState.CLOSED
                self._log.info("Close confirmed (state=CLOSED) — proceeding with reconnect")
                self._ac.client = None
                await asyncio.sleep(2.0)
                await self._attempt_connect()
            else:
                self._lifecycle_state = ConnectionLifecycleState.CLOSE_UNKNOWN
                self._log.warning(
                    "Disconnect status UNKNOWN — retaining Client reference, "
                    "blocking same-key reconnect (state=CLOSE_UNKNOWN)"
                )
                raise CloseUnknownError(
                    f"[Account{self._cfg.index}] Disconnect unconfirmed (CLOSE_UNKNOWN). "
                    "Old Client retained. Reconnect blocked until closure confirmed."
                )

    async def _controlled_disconnect(self, client) -> str:
        """
        Perform supervised disconnect with explicit result.

        Returns:
            "confirmed" — transport closed, SQLite handle released
            "unknown"   — timeout, exception, or cancellation; closure not verified
        """
        try:
            # Telethon disconnect with timeout
            await asyncio.wait_for(client.disconnect(), timeout=10.0)

            # Verify local transport state
            if not client.is_connected():
                self._log.debug("Telethon reports disconnected")
                return "confirmed"
            else:
                self._log.warning("Telethon disconnect returned but client.is_connected() still True")
                return "unknown"

        except asyncio.TimeoutError:
            self._log.warning("Disconnect timeout (10s) — transport closure unconfirmed")
            return "unknown"
        except asyncio.CancelledError:
            self._log.warning("Disconnect task cancelled — cleanup supervised")
            # Shield the actual disconnect from cancellation
            try:
                await asyncio.wait_for(client.disconnect(), timeout=5.0)
            except Exception:
                pass
            return "unknown"
        except Exception as exc:
            self._log.warning("Disconnect error: %s — closure unconfirmed", exc)
            return "unknown"

    @retry(
        stop=stop_after_attempt(5),
        wait=_wait_with_flood,
        retry=retry_if_exception_type((
            ConnectionError,
            OSError,
            asyncio.TimeoutError,
            sqlite3.OperationalError,
            asyncio.IncompleteReadError,  # EOFError subclass; not caught by OSError
            errors.FloodError,  # v3.2.15: FloodWaitError, FloodPremiumWaitError, SlowModeWaitError
        )),
        # v3.1.9: `_tenacity_retry_log` (module-level, created via this
        # project's own get_logger() factory) replaces the raw loguru
        # `logger` singleton previously passed here — same reasoning as
        # the rest of this file's v3.1.9 change (see module docstring).
        # This decorator runs at class-definition time, before any
        # AccountReconnector instance (and therefore any self._log)
        # exists, so it needs its own module-level logger rather than
        # an instance attribute.
        before_sleep=before_sleep_log(_tenacity_retry_log, logging.DEBUG),
        reraise=True,
    )
    async def _attempt_connect(self) -> None:
        """
        Build a fresh TelegramClient and connect. Retried by tenacity.

        Phase 1 (F-11): Initial connect retries must close partial attempts
        before retrying. The lifecycle lock ensures we don't create a new
        Client while a previous attempt is in CLOSE_UNKNOWN.

        A new client instance is created on every attempt so that a
        failed connect() (which may leave the client in a bad internal
        state) never pollutes the next retry.

        On any exception we disconnect the failed client and wait an
        extra second before tenacity fires the next attempt, giving
        SQLite additional time to release the session file lock.

        CRITICAL: On success, calls loader.reattach() to re-register all
        module handlers on the new client. Without this the bot reconnects
        but stays "deaf" — unable to respond to any commands.
        """
        # Phase 1 (F-11): Verify we're not in a blocked state
        async with self._lifecycle_lock:
            if self._lifecycle_state == ConnectionLifecycleState.CLOSE_UNKNOWN:
                raise CloseUnknownError(
                    f"[Account{self._cfg.index}] Cannot connect: previous attempt CLOSE_UNKNOWN. "
                    "Manual intervention required."
                )
            if self._lifecycle_state == ConnectionLifecycleState.QUARANTINED:
                raise KeyQuarantinedError(
                    f"[Account{self._cfg.index}] Cannot connect: authorization key quarantined. "
                    "New login required."
                )
            self._lifecycle_state = ConnectionLifecycleState.CONNECTING

        new_client = self._ac.rebuild()
        try:
            # Connect (raises OSError / sqlite3.OperationalError on lock)
            await asyncio.wait_for(new_client.connect(), timeout=30.0)

            # Verify session is still valid
            authorized = await asyncio.wait_for(
                new_client.is_user_authorized(), timeout=10.0
            )
            if not authorized:
                # Not authorized: tenacity must not retry this (it is not one
                # of the retry types below), and run() answers it with a long
                # escalating wait rather than its usual 5 s catch-all retry.
                self._notify(connected=False)
                raise _AuthorizationLost(
                    f"[Account{self._cfg.index}] Not authorized after reconnect "
                    "— session file may be invalid. Run add_account.py to re-login."
                )

            self._log.success("Reconnected and authorized.")
            self._ac.commit_session()

            # v3.2.15 (Phase 3): Update DC ID for CF mode dynamic probe target
            if self._conn is not None and self._conn.is_cf():
                try:
                    new_dc_id = await self._ac.get_user_dc_id()
                    if new_dc_id != self._dc_id:
                        self._log.info("[Account%d] DC ID updated: %d -> %d", self._cfg.index, self._dc_id, new_dc_id)
                        self._dc_id = new_dc_id
                except Exception as exc:
                    self._log.warning("[Account%d] Failed to update DC ID: %s", self._cfg.index, exc)

            # Re-register all module handlers on the new client
            await self._reattach_handlers(new_client)

            # v3.1.1: (re)start the instant-disconnect watcher on the new
            # client — it must always track whichever client is current.
            self._start_disconnect_watcher(new_client)

            # Phase 1 (F-01, F-11): Mark lifecycle as CONNECTED on success
            async with self._lifecycle_lock:
                self._lifecycle_state = ConnectionLifecycleState.CONNECTED

            # Phase 3 (F-02): Reset all failure counters on success
            self._consecutive_failures = 0
            self._rpc_failures = 0
            self._transport_failures = 0
            self._auth_failures = 0
            self._auth_loss_logged = False
            self._notify(connected=True)
            self._log.success("Reconnected and authorized successfully.")
            if self._health_monitor:
                await self._health_monitor.update()

        except errors.AuthKeyError as exc:
            # AuthKeyDuplicatedError (406) and other AuthKeyError subclasses
            # (SESSION_REVOKED, AUTH_KEY_UNREGISTERED, etc.) are permanent
            # authorization losses. Tenacity must not retry.
            # Phase 1 (F-01): Mark as QUARANTINED — never auto-retry same key
            async with self._lifecycle_lock:
                self._lifecycle_state = ConnectionLifecycleState.QUARANTINED

            try:
                await asyncio.wait_for(new_client.disconnect(), timeout=3.0)
            except Exception:
                pass

            # For ALL AuthKeyError types, try the recovery hook if available.
            # The hook classifies and handles appropriately (e.g., BANNED → UNRECOVERABLE).
            result = await self._try_recovery_hook(exc, f"AuthKeyError detected ({type(exc).__name__})")
            if result == RecoveryResult.RECOVERED:
                # The hook already updated the AccountClient's session string:
                # force a rebuild with the new session.
                await self._rebuild_client_with_retry()
                return

            # For all AuthKeyError (if hook failed/unavailable)
            # convert to _AuthorizationLost so run() applies escalating backoff
            raise _AuthorizationLost(
                f"[Account{self._cfg.index}] Authorization lost: {exc}"
            ) from exc
        except Exception:
            # Phase 1 (F-11): Clean up failed connect attempt
            # Mark lifecycle appropriately based on whether we had a partial connection
            # Close first, then record the REAL outcome: only an unconfirmed close is
            # CLOSE_UNKNOWN. Otherwise tenacity's next attempt would hit the
            # "previous attempt CLOSE_UNKNOWN" guard and the retry could never work.
            confirmed = False
            try:
                await asyncio.wait_for(new_client.disconnect(), timeout=3.0)
                confirmed = not new_client.is_connected()
            except Exception:
                pass
            async with self._lifecycle_lock:
                if self._lifecycle_state == ConnectionLifecycleState.CONNECTING:
                    if confirmed:
                        self._lifecycle_state = ConnectionLifecycleState.CLOSED
                    else:
                        self._lifecycle_state = ConnectionLifecycleState.CLOSE_UNKNOWN
                        self._log.warning("Connect failed and close unconfirmed — state=CLOSE_UNKNOWN")
            await asyncio.sleep(1.0)
            raise


# ── Public API ───────────────────────────────────────────────────────────────

__all__ = [
    "AccountReconnector",
    "NetworkState",
    "detect_network_state",
]
