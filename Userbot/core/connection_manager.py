"""
Userbot/core/connection_manager.py
════════════════════════════════════════════════════════════════
SessionConnectionManager — Central lifecycle owner for all Telegram
Client connections using existing authorization keys.

Single authority for connection lifecycle. No caller should instantiate a
second active-key TelegramClient directly.

Responsibilities:
- Maintain live Client registry per auth-key fingerprint + main/RPC DC scope
- Own connect/disconnect/reconnect operations with explicit state machine
- Serialize lifecycle operations for the same authorization key
- Keep Client references in CLOSE_UNKNOWN until closure is confirmed
- Distinguish Active, Standby, new-login, imported sessions
- Expose health check using EXISTING registered Client (never creates new)
- Expose distinct-Standby probe path AFTER fingerprint comparison
- Refuse Standby promotion if fingerprints match or user identity differs
- Provide shutdown-all and diagnostics

Lock separation:
- SessionStore coordination lock protects sessions.json consistency
- ConnectionManager network lock protects Client ownership/transport lifecycle
- Process lock (data/teleweave.lock) protects cross-process usage
- Fixed lock order: process → storage → network (never hold storage across network ops)

Refusals are TYPED (core/exceptions.py): DuplicateKeyError,
CloseUnknownError, KeyQuarantinedError, AuthorizationLostError. They are all
RuntimeError subclasses and keep their historical message text, so callers
may use ``isinstance`` instead of matching message strings.

The connection state enum is the one in core/structured_logging.py (this
module used to define its own copy with different value types).
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable, Optional

from telethon import TelegramClient
from telethon.sessions import StringSession, Session

from Userbot.core.exceptions import (
    AuthorizationLostError,
    CloseUnknownError,
    DuplicateKeyError,
    KeyQuarantinedError,
)
from Userbot.core.logging_setup import get_logger, mask_phone
from Userbot.core.structured_logging import (
    ConnectionState,
    SessionSlot,
    create_lifecycle_context,
    log_connect_start,
    log_connect_success,
    log_connect_failed,
    log_disconnect_start,
    log_disconnect_success,
    log_disconnect_timeout,
    log_disconnect_error,
    log_health_check_start,
    log_health_check_success,
    log_health_check_failed,
    log_standby_probe_start,
    log_standby_probe_success,
    log_standby_probe_failed,
    log_standby_probe_rejected,
    log_auth_key_quarantined,
    log_new_auth_lease_created,
    log_new_auth_lease_bound,
    log_new_auth_lease_released,
)

if TYPE_CHECKING:
    from Userbot.config.models import AccountConfig, ConnectionSettings

log = get_logger(__name__)

#: States in which a client for the key is (or may still be) open.
_OPEN_STATES = (
    ConnectionState.CONNECTING,
    ConnectionState.CONNECTED,
    ConnectionState.DEGRADED,
    ConnectionState.DISCONNECTING,
)

#: Provisional leases older than this are dropped when a new lease is created
#: (a login flow that never released its lease — crash, killed CLI).
_LEASE_TTL_S = 3600.0


def _env_float(key: str, default: float) -> float:
    """Read *key* from the environment as a float, or *default* on any error."""
    try:
        raw = os.environ.get(key, "").strip()
        return float(raw) if raw else default
    except ValueError:
        return default


def _elapsed_ms(start: float) -> int:
    """Milliseconds since *start* (a time.monotonic() value; immune to wall-clock jumps)."""
    return int((time.monotonic() - start) * 1000)


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(slots=True)
class ClientRegistration:
    """Registration record for a live TelegramClient."""
    client: TelegramClient
    client_instance_id: str
    auth_key_fingerprint: str  # Full SHA-256 hex digest
    session_slot: str          # 'active', 'standby', 'new_standby', 'imported', 'new_login'
    account_index: int
    dc_id: int
    transport_mode: str
    state: ConnectionState = ConnectionState.CONNECTING
    created_at: datetime = field(default_factory=_now)
    last_state_change: datetime = field(default_factory=_now)


@dataclass(slots=True)
class ProvisionalLease:
    """Provisional reservation for new authorization (no fingerprint yet)."""
    lease_id: str
    account_index: int
    phone: str
    api_id: int
    created_at: datetime = field(default_factory=_now)
    bound_fingerprint: Optional[str] = None  # Set after login completes


# ── Fingerprint Helper ────────────────────────────────────────────────────────

def compute_auth_key_fingerprint(session: Session) -> str:
    """
    Compute full SHA-256 digest of authorization key.

    Use the full digest internally, never truncated.
    Never logs raw auth key or StringSession.
    """
    auth_key = getattr(session, "auth_key", None)
    key = getattr(auth_key, "key", None) if auth_key is not None else None
    if not key:
        return ""
    return hashlib.sha256(bytes(key)).hexdigest()


def fingerprint_from_string_session(session_string: str) -> str:
    """Extract fingerprint from a StringSession string without connecting.

    Returns "" for anything that is not a usable session string. (Telethon's
    decoder raises assorted exception types — ValueError, binascii.Error,
    struct.error — depending on how the string is damaged; callers only need
    to know "no valid key".)
    """
    try:
        session = StringSession(session_string)
    except Exception:
        return ""
    return compute_auth_key_fingerprint(session)


def _dc_from_session_string(session_string: str, default: int = 2) -> int:
    """DC id stored inside a StringSession (known BEFORE connecting)."""
    try:
        dc_id = StringSession(session_string).dc_id
        return int(dc_id) if dc_id else default
    except Exception:
        return default


# ── Connection Manager ────────────────────────────────────────────────────────

class SessionConnectionManager:
    """
    Central lifecycle owner for all Telegram Client connections.

    One instance per process (event loop). Used by:
    - AccountClient.build()/rebuild()
    - AccountReconnector
    - SessionRotator (Active health, Standby probes)
    - CompositionRoot startup/shutdown
    - CLI actions (verify, re-login, import, failover)

    No ordinary caller should instantiate a second active-key TelegramClient directly.
    """

    def __init__(self) -> None:
        # Registry: fingerprint -> ClientRegistration (main/RPC DC scope)
        self._registry: dict[str, ClientRegistration] = {}

        # Provisional leases for new logins: lease_id -> ProvisionalLease
        self._provisional_leases: dict[str, ProvisionalLease] = {}

        # Per-fingerprint locks for serializing lifecycle operations. (All
        # registry mutations happen inside the fingerprint's lock with no
        # await between check and set, so no global registry lock is needed.)
        self._fingerprint_locks: dict[str, asyncio.Lock] = {}

        # True only WHILE shutdown_all() runs: stops a racing reconnect from
        # opening a fresh connection in the middle of process shutdown.
        self._shutting_down = False

        log.info("SessionConnectionManager initialized")

    # ── Lock Management ─────────────────────────────────────────────────────

    def _get_fingerprint_lock(self, fingerprint: str) -> asyncio.Lock:
        """Get or create lock for a specific fingerprint."""
        if fingerprint not in self._fingerprint_locks:
            self._fingerprint_locks[fingerprint] = asyncio.Lock()
        return self._fingerprint_locks[fingerprint]

    # ── Internal helpers ────────────────────────────────────────────────────

    @staticmethod
    def _detect_dc_id(client, default: int = 2) -> int:
        """DC the client is actually connected to (authoritative: session.dc_id)."""
        dc_id = getattr(getattr(client, "session", None), "dc_id", None)
        try:
            return int(dc_id) if dc_id else default
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _expected_user_id(account_config) -> Optional[int]:
        """Expected Telegram user id, tolerating dict or dataclass ``two_fa``."""
        two_fa = getattr(account_config, "two_fa", None)
        raw = two_fa.get("user_id") if isinstance(two_fa, dict) else getattr(two_fa, "user_id", None)
        try:
            return int(raw) if raw else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    async def _safe_disconnect(client, timeout: float = 5.0) -> None:
        """Best-effort bounded disconnect for temporary (unregistered) clients."""
        try:
            await asyncio.wait_for(client.disconnect(), timeout=timeout)
        except Exception:
            pass

    @staticmethod
    def _build_probe_client(account_config, connection_settings, session_string: str) -> TelegramClient:
        """Build the (unregistered) client used by standby connect/probe."""
        from Userbot.core.connection_selector import connection_mode_kwargs
        from telethon.network.connection import ConnectionTcpAbridged

        # connection_mode_kwargs always returns a "connection" key.
        kwargs = connection_mode_kwargs(connection_settings, default_connection=ConnectionTcpAbridged)
        return TelegramClient(
            StringSession(session_string), account_config.api_id, account_config.api_hash, **kwargs
        )

    @staticmethod
    def _set_state(registration: ClientRegistration, state: ConnectionState) -> None:
        registration.state = state
        registration.last_state_change = _now()

    @staticmethod
    def _require_fingerprint(session_string: str, what: str = "Session string") -> str:
        fingerprint = fingerprint_from_string_session(session_string)
        if not fingerprint:
            raise ValueError(f"{what} does not contain valid authorization key")
        return fingerprint

    def _refuse_if_shutting_down(self) -> None:
        if self._shutting_down:
            raise RuntimeError("Connection manager is shutting down — new connections are refused")

    async def _abort_connect(self, registration: ClientRegistration, fingerprint: str) -> bool:
        """Clean up after a failed/cancelled connect; returns True if closure was confirmed.

        Confirmed close -> registry entry removed. Unconfirmed -> entry is kept
        in CLOSE_UNKNOWN (client reference retained) so the key is never opened twice.
        Runs on CancelledError too, so a cancelled connect cannot leave the
        registration stuck in CONNECTING.
        """
        client = registration.client
        closed = False
        try:
            await asyncio.wait_for(client.disconnect(), timeout=5.0)
            closed = not client.is_connected()
        except Exception:
            closed = False
        finally:
            if closed:
                if self._registry.get(fingerprint) is registration:
                    self._registry.pop(fingerprint, None)
            else:
                self._set_state(registration, ConnectionState.CLOSE_UNKNOWN)
        return closed

    async def _confirm_close_unknown(self, registration: ClientRegistration, fingerprint: str) -> bool:
        """Retry closing a CLOSE_UNKNOWN registration; True if now confirmed closed."""
        try:
            await asyncio.wait_for(registration.client.disconnect(), timeout=10.0)
        except Exception:
            return False
        if registration.client.is_connected():
            return False
        self._set_state(registration, ConnectionState.CLOSED)
        if self._registry.get(fingerprint) is registration:
            self._registry.pop(fingerprint, None)
        return True

    @staticmethod
    def _refuse_blocked_state(existing: ClientRegistration, fingerprint: str, *, standby: bool = False) -> None:
        """Raise the typed refusal for a registration that blocks a new connect."""
        label = "Standby fingerprint" if standby else f"Authorization key {fingerprint[:16]}..."
        if existing.state in _OPEN_STATES:
            if standby:
                raise DuplicateKeyError(
                    f"Standby fingerprint {fingerprint[:16]}... already connected "
                    f"(state={existing.state.name}, slot={existing.session_slot})"
                )
            raise DuplicateKeyError(
                f"Authorization key {fingerprint[:16]}... already has a live connection "
                f"(state={existing.state.name}, slot={existing.session_slot}). "
                "Cannot open duplicate Active connection."
            )
        if existing.state == ConnectionState.CLOSE_UNKNOWN:
            if standby:
                raise CloseUnknownError("Standby fingerprint in CLOSE_UNKNOWN. Previous disconnect unconfirmed.")
            raise CloseUnknownError(
                f"{label} in CLOSE_UNKNOWN state. "
                "Previous disconnect unconfirmed. Manual intervention required."
            )
        if existing.state == ConnectionState.QUARANTINED:
            if standby:
                raise KeyQuarantinedError("Standby fingerprint is QUARANTINED. Cannot use.")
            raise KeyQuarantinedError(f"{label} is QUARANTINED. New login required.")
        # CLOSED or IDLE: a new client may replace the entry.

    async def quarantine(self, account_index: int, fingerprint: str, reason: str) -> None:
        """Mark a key QUARANTINED (AUTH_KEY_DUPLICATED / revoked): close it, never auto-retry.

        A key that has no registration yet (for example a standby that failed
        its probe with AUTH_KEY_DUPLICATED) gets a client-less QUARANTINED
        entry, so a later connect of the same key is refused instead of
        silently allowed.
        """
        lock = self._get_fingerprint_lock(fingerprint)
        async with lock:
            registration = self._registry.get(fingerprint)
            if registration is None:
                self._registry[fingerprint] = ClientRegistration(
                    client=None,  # type: ignore[arg-type]  # nothing is open for this key
                    client_instance_id=str(uuid.uuid4()),
                    auth_key_fingerprint=fingerprint,
                    session_slot="active",
                    account_index=account_index,
                    dc_id=2,
                    transport_mode="unknown",
                    state=ConnectionState.QUARANTINED,
                )
                log.error("[Account%d] Authorization key %s QUARANTINED without a live client (%s)",
                          account_index, fingerprint[:16], reason)
                return
            if registration.account_index != account_index:
                raise RuntimeError(
                    f"Fingerprint {fingerprint[:16]}... belongs to account {registration.account_index}, "
                    f"not {account_index}"
                )
            if registration.client is not None:
                try:
                    await asyncio.wait_for(registration.client.disconnect(), timeout=5.0)
                except Exception:
                    pass
            self._set_state(registration, ConnectionState.QUARANTINED)
            log.error("[Account%d] Authorization key %s QUARANTINED (%s)",
                      account_index, fingerprint[:16], reason)
            try:
                ctx = create_lifecycle_context(
                    account_index=account_index,
                    session_slot=self._slot_enum(registration.session_slot),
                    transport_mode=registration.transport_mode,
                    client_instance_id=registration.client_instance_id,
                    dc_id=registration.dc_id,
                    auth_key_fingerprint=fingerprint,
                )
                log_auth_key_quarantined(ctx, reason)
            except Exception:
                pass

    async def clear_quarantine(self, fingerprint: str) -> bool:
        """Lift a QUARANTINED mark (explicit operator action). True if one was cleared.

        The key is NOT reconnected; the next connect_active() may now proceed.
        Only do this when the cause is resolved (e.g. the other process that
        caused AUTH_KEY_DUPLICATED is gone).
        """
        lock = self._get_fingerprint_lock(fingerprint)
        async with lock:
            registration = self._registry.get(fingerprint)
            if registration is None or registration.state != ConnectionState.QUARANTINED:
                return False
            self._registry.pop(fingerprint, None)
            log.warning("[Account%d] Quarantine cleared for key %s",
                        registration.account_index, fingerprint[:16])
            return True

    @staticmethod
    def _slot_enum(slot: str) -> SessionSlot:
        try:
            return SessionSlot(slot)
        except ValueError:
            return SessionSlot.ACTIVE

    # ── Public API: Active Session ──────────────────────────────────────────

    async def _open_active_locked(
        self,
        account_config: "AccountConfig",
        connection_settings: "ConnectionSettings",
        session_string: str,
        fingerprint: str,
        client_factory: Callable[[], TelegramClient],
        *,
        reconnect: bool,
    ) -> TelegramClient:
        """Create, register, connect and verify the Active client.

        Caller holds the fingerprint lock and has already dealt with any
        existing registration.
        """
        client = client_factory()
        client_instance_id = str(uuid.uuid4())
        dc_id = _dc_from_session_string(session_string)
        transport = connection_settings.describe()

        registration = ClientRegistration(
            client=client,
            client_instance_id=client_instance_id,
            auth_key_fingerprint=fingerprint,
            session_slot="active",
            account_index=account_config.index,
            dc_id=dc_id,
            transport_mode=transport,
            state=ConnectionState.CONNECTING,
        )
        self._registry[fingerprint] = registration

        ctx = create_lifecycle_context(
            account_index=account_config.index,
            session_slot=SessionSlot.ACTIVE,
            transport_mode=transport,
            client_instance_id=client_instance_id,
            dc_id=dc_id,
            auth_key_fingerprint=fingerprint,
        )
        log_connect_start(ctx)
        if reconnect:
            log.info("[Account%d] Reconnect: new Active registered (fingerprint=%s, instance=%s)",
                     account_config.index, fingerprint[:16], client_instance_id[:8])

        start = time.monotonic()
        connect_timeout = max(5.0, _env_float("ACTIVE_CONNECT_TIMEOUT", 45.0))
        rpc_timeout = max(5.0, _env_float("ACTIVE_AUTH_CHECK_TIMEOUT", 15.0))
        try:
            await asyncio.wait_for(client.connect(), timeout=connect_timeout)

            # Verify authorization. On failure just raise: the handler below
            # performs the single, supervised cleanup and logs it once.
            if not await asyncio.wait_for(client.is_user_authorized(), timeout=rpc_timeout):
                raise AuthorizationLostError(
                    "Session not authorized after reconnect" if reconnect else "Session not authorized after connect"
                )

            registration.dc_id = self._detect_dc_id(client, registration.dc_id)
            self._set_state(registration, ConnectionState.CONNECTED)
            log_connect_success(ctx, _elapsed_ms(start))
            if reconnect:
                log.info("[Account%d] Reconnect successful (fingerprint=%s, DC=%d)",
                         account_config.index, fingerprint[:16], registration.dc_id)
            else:
                log.info("[Account%d] Active connected (fingerprint=%s, DC=%d)",
                         account_config.index, fingerprint[:16], registration.dc_id)
            return client

        except BaseException as exc:
            # BaseException: a cancelled connect must not leave CONNECTING behind
            closed = await self._abort_connect(registration, fingerprint)
            if isinstance(exc, Exception):
                log_connect_failed(
                    ctx, exc, _elapsed_ms(start),
                    state_after=ConnectionState.CLOSED if closed else ConnectionState.CLOSE_UNKNOWN,
                )
            raise

    async def connect_active(
        self,
        account_config: "AccountConfig",
        connection_settings: "ConnectionSettings",
        session_string: str,
        client_factory: Callable[[], TelegramClient],
    ) -> TelegramClient:
        """
        Connect the Active session for an account.

        Args:
            account_config: Account configuration
            connection_settings: System-wide connection settings
            session_string: Active session string from sessions.json
            client_factory: Callable that creates a new TelegramClient instance

        Returns:
            Connected TelegramClient (registered as Active)

        Raises:
            DuplicateKeyError: the key already has a live connection
            CloseUnknownError: the previous disconnect is unconfirmed
            KeyQuarantinedError: the key is quarantined
            AuthorizationLostError: connected but the session is no longer authorized
            (all RuntimeError subclasses)
        """
        self._refuse_if_shutting_down()
        fingerprint = self._require_fingerprint(session_string)

        lock = self._get_fingerprint_lock(fingerprint)
        async with lock:
            existing = self._registry.get(fingerprint)
            if existing is not None:
                self._refuse_blocked_state(existing, fingerprint)
            return await self._open_active_locked(
                account_config, connection_settings, session_string, fingerprint,
                client_factory, reconnect=False,
            )

    async def disconnect_active(self, account_index: int, fingerprint: str) -> bool:
        """
        Disconnect the Active session for an account.

        Args:
            account_index: Account index
            fingerprint: Full SHA-256 fingerprint of the auth key

        Returns:
            True if close confirmed, False if CLOSE_UNKNOWN
        """
        lock = self._get_fingerprint_lock(fingerprint)
        async with lock:
            registration = self._registry.get(fingerprint)
            if registration is None:
                log.warning("[Account%d] No registration for fingerprint %s", account_index, fingerprint[:16])
                return True  # Nothing to disconnect

            if registration.account_index != account_index:
                raise RuntimeError(
                    f"Fingerprint {fingerprint[:16]}... belongs to account {registration.account_index}, "
                    f"not {account_index}"
                )

            return await self._controlled_disconnect(registration, fingerprint)

    async def reconnect_active(
        self,
        account_config: "AccountConfig",
        connection_settings: "ConnectionSettings",
        session_string: str,
        client_factory: Callable[[], TelegramClient],
    ) -> TelegramClient:
        """
        Reconnect the Active session (used by AccountReconnector).

        This performs controlled disconnect of old client, then connects new one.
        """
        self._refuse_if_shutting_down()
        fingerprint = self._require_fingerprint(session_string)

        lock = self._get_fingerprint_lock(fingerprint)
        async with lock:
            existing = self._registry.get(fingerprint)
            if existing is not None:
                if existing.state in _OPEN_STATES:
                    close_confirmed = await self._controlled_disconnect(existing, fingerprint)
                    if not close_confirmed:
                        # CLOSE_UNKNOWN - retain reference, block reconnect
                        raise CloseUnknownError(
                            f"[Account{account_config.index}] Disconnect unconfirmed (CLOSE_UNKNOWN). "
                            "Old Client retained. Reconnect blocked until closure confirmed."
                        )
                if existing.state == ConnectionState.QUARANTINED:
                    raise KeyQuarantinedError(
                        f"[Account{account_config.index}] Authorization key {fingerprint[:16]}... is QUARANTINED. "
                        "New login required."
                    )
                if existing.state == ConnectionState.CLOSE_UNKNOWN:
                    if not await self._confirm_close_unknown(existing, fingerprint):
                        raise CloseUnknownError(
                            f"[Account{account_config.index}] Previous Client still in CLOSE_UNKNOWN. "
                            "Reconnect blocked until closure confirmed."
                        )

            return await self._open_active_locked(
                account_config, connection_settings, session_string, fingerprint,
                client_factory, reconnect=True,
            )

    async def run_active_health_check(self, fingerprint: str) -> bool:
        """
        Run health check on the registered Active client.

        Uses the EXISTING registered client, NEVER creates a new one.

        Args:
            fingerprint: Full SHA-256 fingerprint

        Returns:
            True if healthy, False if degraded/failed
        """
        registration = self._registry.get(fingerprint)
        if registration is None:
            log.warning("Health check: no registration for fingerprint %s", fingerprint[:16])
            return False

        if registration.session_slot != "active":
            log.warning("Health check: registration is not Active (slot=%s)", registration.session_slot)
            return False

        # DEGRADED is checked too: a successful probe is what brings it back to CONNECTED.
        if registration.state not in (ConnectionState.CONNECTED, ConnectionState.DEGRADED):
            log.warning("Health check: client not CONNECTED (state=%s)", registration.state.name)
            return False

        client = registration.client
        if not client.is_connected():
            log.warning("Health check: client.is_connected() is False")
            self._mark_degraded(registration)
            return False

        ctx = create_lifecycle_context(
            account_index=registration.account_index,
            session_slot=SessionSlot.ACTIVE,
            transport_mode=registration.transport_mode,
            client_instance_id=registration.client_instance_id,
            dc_id=registration.dc_id,
            auth_key_fingerprint=fingerprint,
        )
        log_health_check_start(ctx)
        start = time.monotonic()

        try:
            from telethon.tl.functions.updates import GetStateRequest
            await asyncio.wait_for(client(GetStateRequest()), timeout=10.0)
            # Healthy - only DEGRADED returns to CONNECTED. The registration
            # may have moved on (DISCONNECTING/QUARANTINED/...) while the RPC
            # was in flight; such a state must never be overwritten here.
            if registration.state == ConnectionState.DEGRADED:
                self._set_state(registration, ConnectionState.CONNECTED)
            log_health_check_success(ctx, _elapsed_ms(start))
            return True

        except asyncio.TimeoutError:
            log.warning("Active health check timeout (fingerprint=%s)", fingerprint[:16])
            self._mark_degraded(registration)
            log_health_check_failed(ctx, asyncio.TimeoutError("Health check timeout"), _elapsed_ms(start))
            return False
        except Exception as exc:
            log.warning("Active health check error (fingerprint=%s): %s", fingerprint[:16], exc)
            self._mark_degraded(registration)
            log_health_check_failed(ctx, exc, _elapsed_ms(start))
            return False

    def _mark_degraded(self, registration: ClientRegistration) -> None:
        """CONNECTED → DEGRADED, but only from CONNECTED/DEGRADED.

        The health check runs without the fingerprint lock; it must not
        resurrect a registration that a concurrent quarantine()/disconnect
        already moved to QUARANTINED/DISCONNECTING/CLOSED/CLOSE_UNKNOWN
        (overwriting QUARANTINED would let reconnect_active reopen a key
        that was quarantined on purpose).
        """
        if registration.state in (ConnectionState.CONNECTED, ConnectionState.DEGRADED):
            self._set_state(registration, ConnectionState.DEGRADED)

    # ── Public API: Standby Session ─────────────────────────────────────────

    async def connect_standby(
        self,
        account_config: "AccountConfig",
        connection_settings: "ConnectionSettings",
        standby_session_string: str,
        active_fingerprint: str,
    ) -> tuple[TelegramClient, str]:
        """
        Connect a Standby session AFTER fingerprint comparison confirms it's distinct.

        Args:
            account_config: Account configuration
            connection_settings: System-wide connection settings
            standby_session_string: Standby session string
            active_fingerprint: Full SHA-256 fingerprint of Active (for comparison)

        Returns:
            (connected TelegramClient, standby_fingerprint)

        Raises:
            RuntimeError (or a typed subclass): standby fingerprint matches active,
            already registered, unauthorized, or belongs to a different user
        """
        self._refuse_if_shutting_down()
        standby_fingerprint = self._require_fingerprint(standby_session_string, "Standby session string")

        # Compare actual authorization-key identity
        if standby_fingerprint == active_fingerprint:
            raise DuplicateKeyError(
                "Standby uses the same authorization key as Active. "
                "Not a valid backup — cannot connect."
            )

        lock = self._get_fingerprint_lock(standby_fingerprint)
        async with lock:
            existing = self._registry.get(standby_fingerprint)
            if existing is not None:
                self._refuse_blocked_state(existing, standby_fingerprint, standby=True)

            client = self._build_probe_client(account_config, connection_settings, standby_session_string)
            client_instance_id = str(uuid.uuid4())
            dc_id = _dc_from_session_string(standby_session_string)
            transport = connection_settings.describe()

            registration = ClientRegistration(
                client=client,
                client_instance_id=client_instance_id,
                auth_key_fingerprint=standby_fingerprint,
                session_slot="standby",
                account_index=account_config.index,
                dc_id=dc_id,
                transport_mode=transport,
                state=ConnectionState.CONNECTING,
            )
            self._registry[standby_fingerprint] = registration

            ctx = create_lifecycle_context(
                account_index=account_config.index,
                session_slot=SessionSlot.STANDBY,
                transport_mode=transport,
                client_instance_id=client_instance_id,
                dc_id=dc_id,
                auth_key_fingerprint=standby_fingerprint,
            )
            log_connect_start(ctx)
            start = time.monotonic()

            try:
                await asyncio.wait_for(client.connect(), timeout=30.0)

                if not await asyncio.wait_for(client.is_user_authorized(), timeout=10.0):
                    raise RuntimeError("Standby session not authorized")

                # Verify user identity matches expected
                me = await asyncio.wait_for(client.get_me(), timeout=10.0)
                if me is None:
                    raise RuntimeError("Standby session not authorized")
                expected_user_id = self._expected_user_id(account_config)
                if expected_user_id and me.id != int(expected_user_id):
                    raise RuntimeError(
                        f"Standby belongs to different user (expected={expected_user_id}, got={me.id})"
                    )

                registration.dc_id = self._detect_dc_id(client, registration.dc_id)
                self._set_state(registration, ConnectionState.CONNECTED)
                log_connect_success(ctx, _elapsed_ms(start))

                log.info(
                    "[Account%d] Standby connected (fingerprint=%s, user=%d, DC=%d)",
                    account_config.index, standby_fingerprint[:16], me.id, registration.dc_id
                )
                return client, standby_fingerprint

            except BaseException as exc:
                # Single supervised cleanup (also covers cancellation).
                closed = await self._abort_connect(registration, standby_fingerprint)
                if isinstance(exc, Exception):
                    log_connect_failed(
                        ctx, exc, _elapsed_ms(start),
                        state_after=ConnectionState.CLOSED if closed else ConnectionState.CLOSE_UNKNOWN,
                    )
                raise

    async def probe_standby(
        self,
        account_config: "AccountConfig",
        connection_settings: "ConnectionSettings",
        standby_session_string: str,
        active_fingerprint: str,
        expected_user_id: Optional[int] = None,
    ) -> tuple[bool, Optional[str]]:
        """
        Probe a Standby session (connect, verify, disconnect) AFTER fingerprint comparison.

        Only allowed after the fingerprint is proven different from Active.

        The fingerprint lock is held for the whole probe, so the total time
        is bounded (STANDBY_PROBE_TOTAL_TIMEOUT, default 75 s): a failover
        that needs this key must not wait minutes behind a slow probe.

        Args:
            account_config: Account configuration
            connection_settings: System-wide connection settings
            standby_session_string: Standby session string to probe
            active_fingerprint: Active fingerprint for comparison
            expected_user_id: Expected Telegram user ID (optional)

        Returns:
            (is_healthy, standby_fingerprint)
        """
        standby_fingerprint = fingerprint_from_string_session(standby_session_string)
        if not standby_fingerprint:
            return False, None

        dc_id = _dc_from_session_string(standby_session_string)
        transport = connection_settings.describe()

        def _ctx():
            return create_lifecycle_context(
                account_index=account_config.index,
                session_slot=SessionSlot.STANDBY,
                transport_mode=transport,
                client_instance_id=str(uuid.uuid4()),
                dc_id=dc_id,
                auth_key_fingerprint=standby_fingerprint,
            )

        # Compare fingerprints first
        if standby_fingerprint == active_fingerprint:
            log.warning("[Account%d] Standby probe rejected: same fingerprint as Active", account_config.index)
            log_standby_probe_rejected(_ctx(), "same fingerprint as Active", active_fingerprint)
            return False, standby_fingerprint

        # Serialize with any connect/reconnect of the same key, then re-check the registry
        lock = self._get_fingerprint_lock(standby_fingerprint)
        async with lock:
            existing = self._registry.get(standby_fingerprint)
            if existing is not None and existing.state in (
                *_OPEN_STATES, ConnectionState.CLOSE_UNKNOWN, ConnectionState.QUARANTINED,
            ):
                log.warning("[Account%d] Standby probe refused: fingerprint registry state=%s",
                            account_config.index, existing.state.name)
                return False, standby_fingerprint

            ctx = _ctx()
            log_standby_probe_start(ctx)

            connect_timeout = _env_float("STANDBY_PROBE_CONNECT_TIMEOUT", 30.0)
            rpc_timeout = _env_float("STANDBY_PROBE_RPC_TIMEOUT", 10.0)
            total_budget = max(10.0, _env_float("STANDBY_PROBE_TOTAL_TIMEOUT", 75.0))
            max_attempts = 3
            base_delay = 2.0
            # (asyncio.TimeoutError is TimeoutError and ConnectionError is an OSError on 3.11+)
            transient = (TimeoutError, OSError)
            started = time.monotonic()

            for attempt in range(1, max_attempts + 1):
                attempt_start = time.monotonic()
                client = self._build_probe_client(account_config, connection_settings, standby_session_string)
                try:
                    await asyncio.wait_for(client.connect(), timeout=connect_timeout)
                    if not await asyncio.wait_for(client.is_user_authorized(), timeout=rpc_timeout):
                        log_standby_probe_failed(ctx, RuntimeError("Standby not authorized"), _elapsed_ms(attempt_start))
                        return False, standby_fingerprint

                    me = await asyncio.wait_for(client.get_me(), timeout=rpc_timeout)
                    if me is None:
                        log_standby_probe_failed(ctx, RuntimeError("Standby not authorized"), _elapsed_ms(attempt_start))
                        return False, standby_fingerprint
                    if expected_user_id and me.id != expected_user_id:
                        log.warning("[Account%d] Standby probe: different user (expected=%d, got=%d)",
                                    account_config.index, expected_user_id, me.id)
                        log_standby_probe_failed(
                            ctx, RuntimeError(f"Different user (expected={expected_user_id}, got={me.id})"),
                            _elapsed_ms(attempt_start))
                        return False, standby_fingerprint

                    log_standby_probe_success(ctx, _elapsed_ms(attempt_start), me.id)
                    return True, standby_fingerprint
                except transient as exc:
                    log.warning("[Account%d] Standby probe attempt %d/%d failed: %s",
                                account_config.index, attempt, max_attempts, exc)
                    log_standby_probe_failed(ctx, exc, _elapsed_ms(attempt_start))
                    if attempt >= max_attempts:
                        return False, standby_fingerprint
                except Exception as exc:
                    log.warning("[Account%d] Standby probe failed: %s", account_config.index, exc)
                    log_standby_probe_failed(ctx, exc, _elapsed_ms(attempt_start))
                    return False, standby_fingerprint
                finally:
                    # Runs on EVERY outcome (success, rejection, error, cancellation):
                    # a probe must never leave a live connection on the standby key.
                    await self._safe_disconnect(client)

                if time.monotonic() - started + base_delay >= total_budget:
                    log.warning("[Account%d] Standby probe budget (%.0fs) exhausted after attempt %d",
                                account_config.index, total_budget, attempt)
                    return False, standby_fingerprint
                await asyncio.sleep(base_delay)

            return False, standby_fingerprint

    # ── Public API: New Login / Import ──────────────────────────────────────

    def _purge_stale_leases(self) -> None:
        cutoff = _now().timestamp() - _LEASE_TTL_S
        for lease_id in [k for k, v in self._provisional_leases.items() if v.created_at.timestamp() < cutoff]:
            self._provisional_leases.pop(lease_id, None)
            log.warning("Provisional lease %s expired (older than %.0fs) — dropped", lease_id[:8], _LEASE_TTL_S)

    def create_provisional_lease(
        self,
        account_config: "AccountConfig",
    ) -> str:
        """
        Create a provisional lease for a new authorization (before fingerprint exists).

        An empty StringSession() has no fingerprint before login, so the
        account/login operation is reserved first. Leases that were never
        released (crashed CLI) are dropped after an hour.

        Returns:
            lease_id for tracking this login attempt
        """
        self._purge_stale_leases()
        lease_id = str(uuid.uuid4())
        lease = ProvisionalLease(
            lease_id=lease_id,
            account_index=account_config.index,
            phone=account_config.phone,
            api_id=account_config.api_id,
        )
        self._provisional_leases[lease_id] = lease
        log.info("[Account%d] Provisional lease created for new login: %s", account_config.index, lease_id[:8])

        log_new_auth_lease_created(
            account_index=account_config.index,
            lease_id=lease_id,
            phone=mask_phone(account_config.phone),
            transport_mode="unknown",  # Will be determined at connect time
        )
        return lease_id

    def bind_lease_to_fingerprint(self, lease_id: str, fingerprint: str) -> bool:
        """
        Bind a provisional lease to an actual authorization key fingerprint.

        Called after login completes and we have the auth key.
        Verifies the fingerprint is not already owned.

        Returns:
            True if binding successful, False if fingerprint already in use
        """
        lease = self._provisional_leases.get(lease_id)
        if not lease:
            log.warning("Lease %s not found", lease_id[:8])
            return False

        # Check if fingerprint already registered
        if fingerprint in self._registry:
            existing = self._registry[fingerprint]
            if existing.state != ConnectionState.CLOSED:
                log.warning("Fingerprint %s already registered (state=%s)", fingerprint[:16], existing.state.name)
                return False

        lease.bound_fingerprint = fingerprint
        log.info("[Account%d] Lease %s bound to fingerprint %s", lease.account_index, lease_id[:8], fingerprint[:16])

        log_new_auth_lease_bound(
            account_index=lease.account_index,
            lease_id=lease_id,
            fingerprint=fingerprint,
            transport_mode="unknown",  # Will be determined at connect time
        )
        return True

    def release_lease(self, lease_id: str) -> None:
        """Release a provisional lease (on cancellation/failure)."""
        lease = self._provisional_leases.pop(lease_id, None)
        log.debug("Provisional lease released: %s", lease_id[:8])

        log_new_auth_lease_released(
            account_index=lease.account_index if lease is not None else 0, lease_id=lease_id
        )

    # ── Public API: Shutdown & Diagnostics ──────────────────────────────────

    async def _disconnect_fingerprint(self, fingerprint: str) -> None:
        lock = self._get_fingerprint_lock(fingerprint)
        async with lock:
            registration = self._registry.get(fingerprint)
            if registration:
                await self._controlled_disconnect(registration, fingerprint)

    async def shutdown_account(self, account_index: int) -> None:
        """Shutdown all connections for an account (in parallel)."""
        fingerprints = [
            fp for fp, reg in self._registry.items()
            if reg.account_index == account_index
        ]
        await self._disconnect_many(fingerprints)

    async def shutdown_all(self) -> None:
        """Shutdown all connections (process termination), in parallel.

        Each disconnect is bounded (10 s), so total shutdown time no longer
        grows with the number of accounts. While it runs, new connects are
        refused (see ``_shutting_down``).
        """
        self._shutting_down = True
        try:
            await self._disconnect_many(list(self._registry.keys()))
        finally:
            self._shutting_down = False

    async def _disconnect_many(self, fingerprints: list[str]) -> None:
        if not fingerprints:
            return
        results = await asyncio.gather(
            *(self._disconnect_fingerprint(fp) for fp in fingerprints),
            return_exceptions=True,
        )
        for fp, result in zip(fingerprints, results):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, BaseException):
                log.warning("Shutdown of fingerprint %s failed: %s", fp[:16], result)

    def get_connection_state(self, fingerprint: str) -> Optional[ConnectionState]:
        """Get current state for a fingerprint."""
        registration = self._registry.get(fingerprint)
        return registration.state if registration else None

    def get_registration(self, fingerprint: str) -> Optional[ClientRegistration]:
        """Get full registration details (for diagnostics)."""
        return self._registry.get(fingerprint)

    def list_active_registrations(self) -> list[ClientRegistration]:
        """List all currently active/connecting registrations."""
        return [
            reg for reg in self._registry.values()
            if reg.state in (ConnectionState.CONNECTING, ConnectionState.CONNECTED, ConnectionState.DEGRADED)
        ]

    # ── Internal: Controlled Disconnect ─────────────────────────────────────

    async def _controlled_disconnect(self, registration: ClientRegistration, fingerprint: str) -> bool:
        """
        Perform supervised disconnect with explicit result.

        Returns:
            True if close confirmed, False if CLOSE_UNKNOWN (or a disconnect
            is already in flight / the key is quarantined or unconfirmed)
        """
        if registration.state in (
            ConnectionState.DISCONNECTING, ConnectionState.CLOSED, ConnectionState.CLOSE_UNKNOWN,
            ConnectionState.QUARANTINED, ConnectionState.IDLE,
        ):
            return registration.state == ConnectionState.CLOSED

        previous_state = registration.state
        self._set_state(registration, ConnectionState.DISCONNECTING)

        ctx = create_lifecycle_context(
            account_index=registration.account_index,
            session_slot=self._slot_enum(registration.session_slot),
            transport_mode=registration.transport_mode,
            client_instance_id=registration.client_instance_id,
            dc_id=registration.dc_id,
            auth_key_fingerprint=fingerprint,
        )
        log_disconnect_start(ctx, previous_state)

        start = time.monotonic()
        client = registration.client
        log.info("Initiating controlled disconnect (fingerprint=%s, instance=%s)",
                 fingerprint[:16], registration.client_instance_id[:8])

        try:
            await asyncio.wait_for(client.disconnect(), timeout=10.0)

            if not client.is_connected():
                self._set_state(registration, ConnectionState.CLOSED)
                log.info("Close confirmed (fingerprint=%s)", fingerprint[:16])
                log_disconnect_success(ctx, _elapsed_ms(start))

                # Remove from registry after confirmed close
                self._registry.pop(fingerprint, None)
                return True
            else:
                self._set_state(registration, ConnectionState.CLOSE_UNKNOWN)
                log.warning("Disconnect returned but client still connected (fingerprint=%s)", fingerprint[:16])
                log_disconnect_error(ctx, RuntimeError("Client still connected after disconnect"), _elapsed_ms(start))
                return False

        except asyncio.TimeoutError:
            self._set_state(registration, ConnectionState.CLOSE_UNKNOWN)
            log.warning("Disconnect timeout (10s) — closure unconfirmed (fingerprint=%s)", fingerprint[:16])
            log_disconnect_timeout(ctx, _elapsed_ms(start))
            return False
        except asyncio.CancelledError:
            self._set_state(registration, ConnectionState.CLOSE_UNKNOWN)
            log.warning("Disconnect task cancelled — cleanup supervised (fingerprint=%s)", fingerprint[:16])
            # Bounded best-effort close, then propagate the cancellation (never swallow it)
            try:
                await asyncio.wait_for(client.disconnect(), timeout=5.0)
                if not client.is_connected():
                    registration.state = ConnectionState.CLOSED
                    if self._registry.get(fingerprint) is registration:
                        self._registry.pop(fingerprint, None)
            except Exception:
                pass
            log_disconnect_error(ctx, asyncio.CancelledError("Disconnect task cancelled"), _elapsed_ms(start))
            raise
        except Exception as exc:
            self._set_state(registration, ConnectionState.CLOSE_UNKNOWN)
            log.warning("Disconnect error: %s — closure unconfirmed (fingerprint=%s)", exc, fingerprint[:16])
            log_disconnect_error(ctx, exc, _elapsed_ms(start))
            return False


# ── Global Instance ──────────────────────────────────────────────────────────

# Single manager instance per process (event loop). The CLI, composition root,
# reconnector, rotator and AccountClient all share it via get_connection_manager().
_connection_manager: Optional[SessionConnectionManager] = None


def get_connection_manager() -> SessionConnectionManager:
    """Get the global SessionConnectionManager instance."""
    global _connection_manager
    if _connection_manager is None:
        _connection_manager = SessionConnectionManager()
    return _connection_manager


def reset_connection_manager() -> None:
    """Reset the global manager (test hook)."""
    global _connection_manager
    _connection_manager = None


__all__ = [
    "SessionConnectionManager",
    "ConnectionState",
    "ClientRegistration",
    "ProvisionalLease",
    "AuthorizationLostError",
    "CloseUnknownError",
    "DuplicateKeyError",
    "KeyQuarantinedError",
    "compute_auth_key_fingerprint",
    "fingerprint_from_string_session",
    "get_connection_manager",
    "reset_connection_manager",
]
