"""
Userbot/core/connection_manager.py
════════════════════════════════════════════════════════════════
SessionConnectionManager — Central lifecycle owner for all Telegram
Client connections using existing authorization keys.

Phase 2 (F-04, F-05, F-07, F-08): Single authority for connection lifecycle.
No caller should instantiate a second active-key TelegramClient directly.

Responsibilities:
- Maintain live Client registry per auth-key fingerprint + main/RPC DC scope
- Own connect/disconnect/reconnect operations with explicit state machine
- Serialize lifecycle operations for the same authorization key
- Keep Client references and close tasks in CLOSE_UNKNOWN
- Distinguish Active, Standby, new-login, imported sessions
- Expose health check using EXISTING registered Client (never creates new)
- Expose distinct-Standby probe path AFTER fingerprint comparison
- Refuse Standby promotion if fingerprints match or user identity differs
- Provide shutdown-all and diagnostics

Lock separation (F-07):
- SessionStore coordination lock protects sessions.json consistency
- ConnectionManager network lock protects Client ownership/transport lifecycle
- Process lock (data/teleweave.lock) protects cross-process usage
- Fixed lock order: process → storage → network (never hold storage across network ops)
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum, auto
from typing import TYPE_CHECKING, Callable, Optional

from telethon import TelegramClient
from telethon.sessions import StringSession, Session

from Userbot.core.logging_setup import get_logger
from Userbot.core.structured_logging import (
    ConnectionState,
    LifecycleContext,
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
    log_state_transition,
    log_auth_key_duplicated,
    log_auth_key_quarantined,
    log_new_auth_lease_created,
    log_new_auth_lease_bound,
    log_new_auth_lease_released,
)

if TYPE_CHECKING:
    from Userbot.config.models import AccountConfig, ConnectionSettings
    from Userbot.core.telegram_client import AccountClient

log = get_logger(__name__)


def _env_float(key: str, default: float) -> float:
    """Read *key* from the environment as a float, or *default* on any error."""
    try:
        raw = os.environ.get(key, "").strip()
        return float(raw) if raw else default
    except ValueError:
        return default


class AuthorizationLostError(RuntimeError):
    """Transport connected, but the session is no longer authorized (revoked/unregistered).

    Typed so callers (AccountReconnector) can route it to the recovery hook
    instead of string-matching RuntimeError messages.
    """


# ── Connection Lifecycle States (Phase 2: extends Phase 1 states) ────────────

class ConnectionState(Enum):
    """
    Explicit connection lifecycle states for fail-closed management.

    Transitions:
    IDLE -> RESERVED -> CONNECTING -> CONNECTED
    CONNECTED -> DEGRADED -> CONNECTED (recovery)
    CONNECTED -> DISCONNECTING -> CLOSED (clean close)
    DISCONNECTING -> CLOSE_UNKNOWN (timeout/error/cancellation; retain Client ref)
    Any -> QUARANTINED (AUTH_KEY_DUPLICATED / confirmed invalid auth; never auto-retry)
    """
    IDLE = auto()
    RESERVED = auto()          # Provisional lease for new login (no fingerprint yet)
    CONNECTING = auto()
    CONNECTED = auto()
    DEGRADED = auto()
    DISCONNECTING = auto()
    CLOSED = auto()
    CLOSE_UNKNOWN = auto()
    QUARANTINED = auto()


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
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_state_change: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    close_task: Optional[asyncio.Task] = None
    disconnect_started_at: Optional[datetime] = None


@dataclass(slots=True)
class ProvisionalLease:
    """Provisional reservation for new authorization (no fingerprint yet)."""
    lease_id: str
    account_index: int
    phone: str
    api_id: int
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    bound_fingerprint: Optional[str] = None  # Set after login completes


# ── Fingerprint Helper ────────────────────────────────────────────────────────

def compute_auth_key_fingerprint(session: Session) -> str:
    """
    Compute full SHA-256 digest of authorization key.

    Phase 2 (F-05): Use full digest internally, never truncated.
    Never logs raw auth key or StringSession.
    """
    auth_key = getattr(session, "auth_key", None)
    key = getattr(auth_key, "key", None) if auth_key is not None else None
    if not key:
        return ""
    return hashlib.sha256(bytes(key)).hexdigest()


def fingerprint_from_string_session(session_string: str) -> str:
    """Extract fingerprint from a StringSession string without connecting."""
    session = StringSession(session_string)
    return compute_auth_key_fingerprint(session)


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

        # Per-fingerprint locks for serializing lifecycle operations
        self._fingerprint_locks: dict[str, asyncio.Lock] = {}

        # Global lock for registry mutations
        self._registry_lock = asyncio.Lock()

        # Process-level lock integration
        self._process_lock_acquired: bool = False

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
        from Userbot.core.connection_selector import connection_mode_kwargs
        from telethon.network.connection import ConnectionTcpAbridged

        kwargs = {"connection": ConnectionTcpAbridged}
        kwargs.update(connection_mode_kwargs(connection_settings, default_connection=ConnectionTcpAbridged))
        return TelegramClient(
            StringSession(session_string), account_config.api_id, account_config.api_hash, **kwargs
        )

    async def _abort_connect(self, registration: ClientRegistration, fingerprint: str) -> None:
        """Clean up after a failed/cancelled connect.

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
                registration.state = ConnectionState.CLOSE_UNKNOWN
                registration.last_state_change = datetime.now(timezone.utc)

    async def _confirm_close_unknown(self, registration: ClientRegistration, fingerprint: str) -> bool:
        """Retry closing a CLOSE_UNKNOWN registration; True if now confirmed closed."""
        try:
            await asyncio.wait_for(registration.client.disconnect(), timeout=10.0)
        except Exception:
            return False
        if registration.client.is_connected():
            return False
        registration.state = ConnectionState.CLOSED
        registration.last_state_change = datetime.now(timezone.utc)
        if self._registry.get(fingerprint) is registration:
            self._registry.pop(fingerprint, None)
        return True

    async def quarantine(self, account_index: int, fingerprint: str, reason: str) -> None:
        """Mark a key QUARANTINED (AUTH_KEY_DUPLICATED / revoked): close it, never auto-retry."""
        lock = self._get_fingerprint_lock(fingerprint)
        async with lock:
            registration = self._registry.get(fingerprint)
            if registration is None:
                return
            if registration.account_index != account_index:
                raise RuntimeError(
                    f"Fingerprint {fingerprint[:16]}... belongs to account {registration.account_index}, "
                    f"not {account_index}"
                )
            try:
                await asyncio.wait_for(registration.client.disconnect(), timeout=5.0)
            except Exception:
                pass
            registration.state = ConnectionState.QUARANTINED
            registration.last_state_change = datetime.now(timezone.utc)
            log.error("[Account%d] Authorization key %s QUARANTINED (%s)",
                      account_index, fingerprint[:16], reason)

    # ── Public API: Active Session ──────────────────────────────────────────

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
            RuntimeError: If same fingerprint already connected or in CLOSE_UNKNOWN/QUARANTINED
        """
        fingerprint = fingerprint_from_string_session(session_string)
        if not fingerprint:
            raise ValueError("Session string does not contain valid authorization key")

        lock = self._get_fingerprint_lock(fingerprint)
        async with lock:
            # Check existing registration
            existing = self._registry.get(fingerprint)
            if existing is not None:
                if existing.state in (ConnectionState.CONNECTING, ConnectionState.CONNECTED, ConnectionState.DEGRADED, ConnectionState.DISCONNECTING):
                    raise RuntimeError(
                        f"Authorization key {fingerprint[:16]}... already has a live connection "
                        f"(state={existing.state.name}, slot={existing.session_slot}). "
                        "Cannot open duplicate Active connection."
                    )
                if existing.state == ConnectionState.CLOSE_UNKNOWN:
                    raise RuntimeError(
                        f"Authorization key {fingerprint[:16]}... in CLOSE_UNKNOWN state. "
                        "Previous disconnect unconfirmed. Manual intervention required."
                    )
                if existing.state == ConnectionState.QUARANTINED:
                    raise RuntimeError(
                        f"Authorization key {fingerprint[:16]}... is QUARANTINED. "
                        "New login required."
                    )
                # If CLOSED or IDLE, we can proceed (will replace)

            # Create and register new client
            client = client_factory()
            client_instance_id = str(uuid.uuid4())

            registration = ClientRegistration(
                client=client,
                client_instance_id=client_instance_id,
                auth_key_fingerprint=fingerprint,
                session_slot="active",
                account_index=account_config.index,
                dc_id=2,  # Will be updated after connect for CF mode
                transport_mode=connection_settings.describe(),
                state=ConnectionState.CONNECTING,
            )

            self._registry[fingerprint] = registration

            # Structured logging: connect start
            ctx = create_lifecycle_context(
                account_index=account_config.index,
                session_slot=SessionSlot.ACTIVE,
                transport_mode=connection_settings.describe(),
                client_instance_id=client_instance_id,
                dc_id=2,
                auth_key_fingerprint=fingerprint,
            )
            log_connect_start(ctx)

            start_time = datetime.now(timezone.utc)

            try:
                await client.connect()

                # Verify authorization
                if not await client.is_user_authorized():
                    await client.disconnect()
                    self._registry.pop(fingerprint, None)

                    duration_ms = int((datetime.now(timezone.utc) - start_time).total_seconds() * 1000)
                    log_connect_failed(ctx, RuntimeError("Session not authorized after connect"), duration_ms)
                    raise AuthorizationLostError("Session not authorized after connect")

                registration.dc_id = self._detect_dc_id(client, registration.dc_id)

                # Mark connected
                registration.state = ConnectionState.CONNECTED
                registration.last_state_change = datetime.now(timezone.utc)

                duration_ms = int((datetime.now(timezone.utc) - start_time).total_seconds() * 1000)
                log_connect_success(ctx, duration_ms)

                log.info(
                    "[Account%d] Active connected (fingerprint=%s, DC=%d)",
                    account_config.index, fingerprint[:16], registration.dc_id
                )
                return client

            except BaseException as exc:
                # BaseException: a cancelled connect must not leave CONNECTING behind
                await self._abort_connect(registration, fingerprint)
                if isinstance(exc, Exception):
                    duration_ms = int((datetime.now(timezone.utc) - start_time).total_seconds() * 1000)
                    log_connect_failed(ctx, exc, duration_ms)
                raise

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
        fingerprint = fingerprint_from_string_session(session_string)
        if not fingerprint:
            raise ValueError("Session string does not contain valid authorization key")

        lock = self._get_fingerprint_lock(fingerprint)
        async with lock:
            # Disconnect existing if any
            existing = self._registry.get(fingerprint)
            if existing is not None:
                if existing.state in (ConnectionState.CONNECTING, ConnectionState.CONNECTED, ConnectionState.DEGRADED, ConnectionState.DISCONNECTING):
                    close_confirmed = await self._controlled_disconnect(existing, fingerprint)
                    if not close_confirmed:
                        # CLOSE_UNKNOWN - retain reference, block reconnect
                        raise RuntimeError(
                            f"[Account{account_config.index}] Disconnect unconfirmed (CLOSE_UNKNOWN). "
                            "Old Client retained. Reconnect blocked until closure confirmed."
                        )
                if existing.state == ConnectionState.QUARANTINED:
                    raise RuntimeError(
                        f"[Account{account_config.index}] Authorization key {fingerprint[:16]}... is QUARANTINED. "
                        "New login required."
                    )
                if existing.state == ConnectionState.CLOSE_UNKNOWN:
                    if not await self._confirm_close_unknown(existing, fingerprint):
                        raise RuntimeError(
                            f"[Account{account_config.index}] Previous Client still in CLOSE_UNKNOWN. "
                            "Reconnect blocked until closure confirmed."
                        )

            # Create and connect new client
            client = client_factory()
            client_instance_id = str(uuid.uuid4())

            registration = ClientRegistration(
                client=client,
                client_instance_id=client_instance_id,
                auth_key_fingerprint=fingerprint,
                session_slot="active",
                account_index=account_config.index,
                dc_id=2,
                transport_mode=connection_settings.describe(),
                state=ConnectionState.CONNECTING,
            )

            self._registry[fingerprint] = registration
            log.info(
                "[Account%d] Reconnect: new Active registered (fingerprint=%s, instance=%s)",
                account_config.index, fingerprint[:16], client_instance_id[:8]
            )

            try:
                await client.connect()

                if not await client.is_user_authorized():
                    await client.disconnect()
                    self._registry.pop(fingerprint, None)
                    raise AuthorizationLostError("Session not authorized after reconnect")

                registration.dc_id = self._detect_dc_id(client, registration.dc_id)

                registration.state = ConnectionState.CONNECTED
                registration.last_state_change = datetime.now(timezone.utc)

                log.info(
                    "[Account%d] Reconnect successful (fingerprint=%s, DC=%d)",
                    account_config.index, fingerprint[:16], registration.dc_id
                )
                return client

            except BaseException:
                await self._abort_connect(registration, fingerprint)
                raise

    async def run_active_health_check(self, fingerprint: str) -> bool:
        """
        Run health check on the registered Active client.

        Phase 2 (F-04): Uses EXISTING registered client, NEVER creates a new one.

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

        if registration.state != ConnectionState.CONNECTED:
            log.warning("Health check: client not CONNECTED (state=%s)", registration.state.name)
            return False

        client = registration.client
        if not client.is_connected():
            log.warning("Health check: client.is_connected() is False")
            registration.state = ConnectionState.DEGRADED
            registration.last_state_change = datetime.now(timezone.utc)
            return False

        # Structured logging: health check start
        ctx = create_lifecycle_context(
            account_index=registration.account_index,
            session_slot=SessionSlot.ACTIVE,
            transport_mode=registration.transport_mode,
            client_instance_id=registration.client_instance_id,
            dc_id=registration.dc_id,
            auth_key_fingerprint=fingerprint,
        )
        log_health_check_start(ctx)

        start_time = datetime.now(timezone.utc)

        try:
            from telethon.tl.functions.updates import GetStateRequest
            await asyncio.wait_for(client(GetStateRequest()), timeout=10.0)
            # Healthy - ensure state is CONNECTED
            if registration.state == ConnectionState.DEGRADED:
                registration.state = ConnectionState.CONNECTED
                registration.last_state_change = datetime.now(timezone.utc)

            duration_ms = int((datetime.now(timezone.utc) - start_time).total_seconds() * 1000)
            log_health_check_success(ctx, duration_ms)
            return True

        except asyncio.TimeoutError:
            log.warning("Active health check timeout (fingerprint=%s)", fingerprint[:16])
            registration.state = ConnectionState.DEGRADED
            registration.last_state_change = datetime.now(timezone.utc)

            duration_ms = int((datetime.now(timezone.utc) - start_time).total_seconds() * 1000)
            log_health_check_failed(ctx, asyncio.TimeoutError("Health check timeout"), duration_ms)
            return False
        except Exception as exc:
            log.warning("Active health check error (fingerprint=%s): %s", fingerprint[:16], exc)
            registration.state = ConnectionState.DEGRADED
            registration.last_state_change = datetime.now(timezone.utc)

            duration_ms = int((datetime.now(timezone.utc) - start_time).total_seconds() * 1000)
            log_health_check_failed(ctx, exc, duration_ms)
            return False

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
            RuntimeError: If standby fingerprint matches active or already registered
        """
        standby_fingerprint = fingerprint_from_string_session(standby_session_string)
        if not standby_fingerprint:
            raise ValueError("Standby session string does not contain valid authorization key")

        # Phase 2 (F-05): Compare actual authorization-key identity
        if standby_fingerprint == active_fingerprint:
            raise RuntimeError(
                "Standby uses the same authorization key as Active. "
                "Not a valid backup — cannot connect."
            )

        lock = self._get_fingerprint_lock(standby_fingerprint)
        async with lock:
            # Check if already registered
            existing = self._registry.get(standby_fingerprint)
            if existing is not None:
                if existing.state in (ConnectionState.CONNECTING, ConnectionState.CONNECTED, ConnectionState.DEGRADED):
                    raise RuntimeError(
                        f"Standby fingerprint {standby_fingerprint[:16]}... already connected "
                        f"(state={existing.state.name}, slot={existing.session_slot})"
                    )
                if existing.state == ConnectionState.CLOSE_UNKNOWN:
                    raise RuntimeError(
                        f"Standby fingerprint in CLOSE_UNKNOWN. Previous disconnect unconfirmed."
                    )
                if existing.state == ConnectionState.QUARANTINED:
                    raise RuntimeError(
                        f"Standby fingerprint is QUARANTINED. Cannot use."
                    )

            # Create and connect
            from Userbot.core.connection_selector import connection_mode_kwargs
            from telethon.network.connection import ConnectionTcpAbridged

            session = StringSession(standby_session_string)
            kwargs = {"connection": ConnectionTcpAbridged}
            kwargs.update(connection_mode_kwargs(connection_settings, default_connection=ConnectionTcpAbridged))

            client = TelegramClient(session, account_config.api_id, account_config.api_hash, **kwargs)
            client_instance_id = str(uuid.uuid4())

            registration = ClientRegistration(
                client=client,
                client_instance_id=client_instance_id,
                auth_key_fingerprint=standby_fingerprint,
                session_slot="standby",
                account_index=account_config.index,
                dc_id=2,
                transport_mode=connection_settings.describe(),
                state=ConnectionState.CONNECTING,
            )

            self._registry[standby_fingerprint] = registration

            # Structured logging: standby connect start
            ctx = create_lifecycle_context(
                account_index=account_config.index,
                session_slot=SessionSlot.STANDBY,
                transport_mode=connection_settings.describe(),
                client_instance_id=client_instance_id,
                dc_id=2,
                auth_key_fingerprint=standby_fingerprint,
            )
            log_connect_start(ctx)

            start_time = datetime.now(timezone.utc)

            try:
                await asyncio.wait_for(client.connect(), timeout=30.0)

                if not await asyncio.wait_for(client.is_user_authorized(), timeout=10.0):
                    await client.disconnect()
                    self._registry.pop(standby_fingerprint, None)

                    duration_ms = int((datetime.now(timezone.utc) - start_time).total_seconds() * 1000)
                    log_connect_failed(ctx, RuntimeError("Standby session not authorized"), duration_ms)
                    raise RuntimeError("Standby session not authorized")

                # Verify user identity matches expected
                me = await asyncio.wait_for(client.get_me(), timeout=10.0)
                expected_user_id = self._expected_user_id(account_config)
                if expected_user_id and me.id != int(expected_user_id):
                    await client.disconnect()
                    self._registry.pop(standby_fingerprint, None)

                    duration_ms = int((datetime.now(timezone.utc) - start_time).total_seconds() * 1000)
                    log_connect_failed(ctx, RuntimeError(f"Standby belongs to different user (expected={expected_user_id}, got={me.id})"), duration_ms)
                    raise RuntimeError(f"Standby belongs to different user (expected={expected_user_id}, got={me.id})")

                registration.dc_id = self._detect_dc_id(client, registration.dc_id)

                registration.state = ConnectionState.CONNECTED
                registration.last_state_change = datetime.now(timezone.utc)

                log.info(
                    "[Account%d] Standby connected (fingerprint=%s, user=%d, DC=%d)",
                    account_config.index, standby_fingerprint[:16], me.id, registration.dc_id
                )
                return client, standby_fingerprint

            except BaseException:
                await self._abort_connect(registration, standby_fingerprint)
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

        Phase 2 (F-05, F-08): Only allowed after fingerprint proven different from Active.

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

        # Compare fingerprints first (F-05)
        if standby_fingerprint == active_fingerprint:
            log.warning("[Account%d] Standby probe rejected: same fingerprint as Active", account_config.index)
            # Structured logging: probe rejected
            ctx = create_lifecycle_context(
                account_index=account_config.index,
                session_slot=SessionSlot.STANDBY,
                transport_mode=connection_settings.describe(),
                client_instance_id=str(uuid.uuid4()),
                dc_id=2,
                auth_key_fingerprint=standby_fingerprint,
            )
            log_standby_probe_rejected(ctx, "same fingerprint as Active", active_fingerprint)
            return False, standby_fingerprint

        # Serialize with any connect/reconnect of the same key, then re-check the registry
        lock = self._get_fingerprint_lock(standby_fingerprint)
        async with lock:
            existing = self._registry.get(standby_fingerprint)
            if existing is not None and existing.state in (
                ConnectionState.CONNECTING, ConnectionState.CONNECTED, ConnectionState.DEGRADED,
                ConnectionState.DISCONNECTING, ConnectionState.CLOSE_UNKNOWN, ConnectionState.QUARANTINED,
            ):
                log.warning("[Account%d] Standby probe refused: fingerprint registry state=%s",
                            account_config.index, existing.state.name)
                return False, standby_fingerprint

            ctx = create_lifecycle_context(
                account_index=account_config.index,
                session_slot=SessionSlot.STANDBY,
                transport_mode=connection_settings.describe(),
                client_instance_id=str(uuid.uuid4()),
                dc_id=2,
                auth_key_fingerprint=standby_fingerprint,
            )
            log_standby_probe_start(ctx)

            connect_timeout = _env_float("STANDBY_PROBE_CONNECT_TIMEOUT", 30.0)
            rpc_timeout = _env_float("STANDBY_PROBE_RPC_TIMEOUT", 10.0)
            max_attempts = 3
            base_delay = 2.0
            transient = (ConnectionError, asyncio.TimeoutError, TimeoutError, OSError)

            for attempt in range(1, max_attempts + 1):
                attempt_start = datetime.now(timezone.utc)
                client = self._build_probe_client(account_config, connection_settings, standby_session_string)

                def _ms() -> int:
                    return int((datetime.now(timezone.utc) - attempt_start).total_seconds() * 1000)

                try:
                    await asyncio.wait_for(client.connect(), timeout=connect_timeout)
                    if not await asyncio.wait_for(client.is_user_authorized(), timeout=rpc_timeout):
                        log_standby_probe_failed(ctx, RuntimeError("Standby not authorized"), _ms())
                        return False, standby_fingerprint

                    me = await asyncio.wait_for(client.get_me(), timeout=rpc_timeout)
                    if expected_user_id and me.id != expected_user_id:
                        log.warning("[Account%d] Standby probe: different user (expected=%d, got=%d)",
                                    account_config.index, expected_user_id, me.id)
                        log_standby_probe_failed(
                            ctx, RuntimeError(f"Different user (expected={expected_user_id}, got={me.id})"), _ms())
                        return False, standby_fingerprint

                    log_standby_probe_success(ctx, _ms(), me.id)
                    return True, standby_fingerprint
                except transient as exc:
                    log.warning("[Account%d] Standby probe attempt %d/%d failed: %s",
                                account_config.index, attempt, max_attempts, exc)
                    log_standby_probe_failed(ctx, exc, _ms())
                    if attempt >= max_attempts:
                        return False, standby_fingerprint
                except Exception as exc:
                    log.warning("[Account%d] Standby probe failed: %s", account_config.index, exc)
                    log_standby_probe_failed(ctx, exc, _ms())
                    return False, standby_fingerprint
                finally:
                    # Runs on EVERY outcome (success, rejection, error, cancellation):
                    # a probe must never leave a live connection on the standby key.
                    await self._safe_disconnect(client)

                await asyncio.sleep(base_delay)

            return False, standby_fingerprint

    # ── Public API: New Login / Import ──────────────────────────────────────

    def create_provisional_lease(
        self,
        account_config: "AccountConfig",
    ) -> str:
        """
        Create a provisional lease for a new authorization (before fingerprint exists).

        Phase 2 (F-05, 3.9): Empty StringSession() has no fingerprint before login.
        Reserve the account/login operation first.

        Returns:
            lease_id for tracking this login attempt
        """
        lease_id = str(uuid.uuid4())
        lease = ProvisionalLease(
            lease_id=lease_id,
            account_index=account_config.index,
            phone=account_config.phone,
            api_id=account_config.api_id,
        )
        self._provisional_leases[lease_id] = lease
        log.info("[Account%d] Provisional lease created for new login: %s", account_config.index, lease_id[:8])

        # Structured logging: lease created
        log_new_auth_lease_created(
            account_index=account_config.index,
            lease_id=lease_id,
            phone=account_config.phone,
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

        # Structured logging: lease bound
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

        # Structured logging: lease released
        log_new_auth_lease_released(
            account_index=lease.account_index if lease is not None else 0, lease_id=lease_id
        )

    # ── Public API: Shutdown & Diagnostics ──────────────────────────────────

    async def shutdown_account(self, account_index: int) -> None:
        """Shutdown all connections for an account."""
        # Find all registrations for this account
        fingerprints_to_close = [
            fp for fp, reg in self._registry.items()
            if reg.account_index == account_index
        ]

        for fingerprint in fingerprints_to_close:
            lock = self._get_fingerprint_lock(fingerprint)
            async with lock:
                registration = self._registry.get(fingerprint)
                if registration:
                    await self._controlled_disconnect(registration, fingerprint)

    async def shutdown_all(self) -> None:
        """Shutdown all connections (process termination)."""
        fingerprints = list(self._registry.keys())
        for fingerprint in fingerprints:
            lock = self._get_fingerprint_lock(fingerprint)
            async with lock:
                registration = self._registry.get(fingerprint)
                if registration:
                    await self._controlled_disconnect(registration, fingerprint)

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
            True if close confirmed, False if CLOSE_UNKNOWN
        """
        if registration.state == ConnectionState.DISCONNECTING:
            # Already disconnecting - wait for existing task
            if registration.close_task and not registration.close_task.done():
                try:
                    await registration.close_task
                except Exception:
                    pass
            return registration.state == ConnectionState.CLOSED

        if registration.state in (ConnectionState.CLOSED, ConnectionState.CLOSE_UNKNOWN, ConnectionState.QUARANTINED, ConnectionState.IDLE):
            return registration.state == ConnectionState.CLOSED

        registration.state = ConnectionState.DISCONNECTING
        registration.disconnect_started_at = datetime.now(timezone.utc)
        registration.last_state_change = datetime.now(timezone.utc)

        # Structured logging: disconnect start
        ctx = create_lifecycle_context(
            account_index=registration.account_index,
            session_slot=SessionSlot(registration.session_slot),
            transport_mode=registration.transport_mode,
            client_instance_id=registration.client_instance_id,
            dc_id=registration.dc_id,
            auth_key_fingerprint=fingerprint,
        )
        log_disconnect_start(ctx, registration.state)

        start_time = datetime.now(timezone.utc)

        client = registration.client
        log.info("Initiating controlled disconnect (fingerprint=%s, instance=%s)",
                 fingerprint[:16], registration.client_instance_id[:8])

        try:
            await asyncio.wait_for(client.disconnect(), timeout=10.0)

            if not client.is_connected():
                registration.state = ConnectionState.CLOSED
                registration.last_state_change = datetime.now(timezone.utc)
                log.info("Close confirmed (fingerprint=%s)", fingerprint[:16])

                duration_ms = int((datetime.now(timezone.utc) - start_time).total_seconds() * 1000)
                log_disconnect_success(ctx, duration_ms)

                # Remove from registry after confirmed close
                self._registry.pop(fingerprint, None)
                return True
            else:
                registration.state = ConnectionState.CLOSE_UNKNOWN
                registration.last_state_change = datetime.now(timezone.utc)
                log.warning("Disconnect returned but client still connected (fingerprint=%s)", fingerprint[:16])

                duration_ms = int((datetime.now(timezone.utc) - start_time).total_seconds() * 1000)
                log_disconnect_error(ctx, RuntimeError("Client still connected after disconnect"), duration_ms)
                return False

        except asyncio.TimeoutError:
            registration.state = ConnectionState.CLOSE_UNKNOWN
            registration.last_state_change = datetime.now(timezone.utc)
            log.warning("Disconnect timeout (10s) — closure unconfirmed (fingerprint=%s)", fingerprint[:16])

            duration_ms = int((datetime.now(timezone.utc) - start_time).total_seconds() * 1000)
            log_disconnect_timeout(ctx, duration_ms)
            return False
        except asyncio.CancelledError:
            registration.state = ConnectionState.CLOSE_UNKNOWN
            registration.last_state_change = datetime.now(timezone.utc)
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

            duration_ms = int((datetime.now(timezone.utc) - start_time).total_seconds() * 1000)
            log_disconnect_error(ctx, asyncio.CancelledError("Disconnect task cancelled"), duration_ms)
            raise
        except Exception as exc:
            registration.state = ConnectionState.CLOSE_UNKNOWN
            registration.last_state_change = datetime.now(timezone.utc)
            log.warning("Disconnect error: %s — closure unconfirmed (fingerprint=%s)", exc, fingerprint[:16])

            duration_ms = int((datetime.now(timezone.utc) - start_time).total_seconds() * 1000)
            log_disconnect_error(ctx, exc, duration_ms)
            return False


# ── Global Instance ──────────────────────────────────────────────────────────

# Single manager instance per process (event loop)
_connection_manager: Optional[SessionConnectionManager] = None


def get_connection_manager() -> SessionConnectionManager:
    """Get the global SessionConnectionManager instance."""
    global _connection_manager
    if _connection_manager is None:
        _connection_manager = SessionConnectionManager()
    return _connection_manager


def reset_connection_manager() -> None:
    """Reset the global manager (for testing)."""
    global _connection_manager
    _connection_manager = None


__all__ = [
    "SessionConnectionManager",
    "ConnectionState",
    "ClientRegistration",
    "ProvisionalLease",
    "AuthorizationLostError",
    "compute_auth_key_fingerprint",
    "fingerprint_from_string_session",
    "get_connection_manager",
    "reset_connection_manager",
]