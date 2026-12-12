"""
Userbot/core/session_rotator.py
════════════════════════════════════════════════════════════════
SessionRotator — failover + automated standby creation.

This is the ADR-3 recovery hook injected into AccountReconnector.
Rotation is MANDATORY for all accounts (v3.2.15+) — always constructed.

Phases:
  Phase 1 (current): recover() with manual standby, ensure_standby() called at start
  Phase 2+: _create_standby() automated with breaker/vault/notifier
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Optional

from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.auth import (
    AcceptLoginTokenRequest,
    SendCodeRequest,
    SignInRequest,
    SignUpRequest,
)
from telethon.tl.functions.messages import GetDialogsRequest, GetHistoryRequest
from telethon.tl.types import CodeSettings, PeerUser, InputPeerUser

from Userbot.core.logging_setup import get_logger
from Userbot.core.session_store import SessionStore, SessionsDoc, SessionSlot
from Userbot.core.health_monitor import HealthMonitor

if TYPE_CHECKING:
    from Userbot.config.models import AccountConfig, RotationSettings
    from Userbot.core.telegram_client import AccountClient
    from Userbot.core.reconnector import AccountReconnector

from Userbot.core.creation_breaker import CreationBreaker
from Userbot.core.notifier import Notifier
from Userbot.core.session_store import _coordination_lock

# ── Environment helpers ────────────────────────────────────────────────────────
def _env_float(key: str, default: float) -> float:
    """Read *key* from the environment as a float, or *default* on any error."""
    try:
        raw = os.environ.get(key, "").strip()
        return float(raw) if raw else default
    except ValueError:
        return default


def _env_int(key: str, default: int) -> int:
    """Read *key* from the environment as an int, or *default* on any error."""
    try:
        raw = os.environ.get(key, "").strip()
        return int(raw) if raw else default
    except ValueError:
        return default


log = get_logger(__name__)


class AuthLossKind(Enum):
    """Classification of authorization loss."""
    DUPLICATED = "DUPLICATED"      # AuthKeyDuplicatedError (406)
    REVOKED = "REVOKED"            # SESSION_REVOKED (401)
    UNREGISTERED = "UNREGISTERED"  # AUTH_KEY_UNREGISTERED (401)
    BANNED = "BANNED"              # USER_DEACTIVATED / BAN
    OTHER = "OTHER"                # Other AuthKeyError / unauthorized


class RecoveryResult(Enum):
    """Result of recovery hook."""
    RECOVERED = "RECOVERED"          # Failover succeeded, new client ready
    UNRECOVERABLE = "UNRECOVERABLE"  # No standby, or standby also dead, or banned
    DEFER = "DEFER"                  # Let normal reconnector backoff handle it


@dataclass(slots=True)
class SessionRotatorConfig:
    """Configuration for the rotator (extracted from AccountConfig.rotation).

    Rotation is MANDATORY for all accounts (enabled by default, non-configurable).
    The 'enabled' field was removed in v3.2.15 — rotation is always on.

    All values can be overridden via environment variables:
    - SESSION_MAX_CREATIONS_24H: Circuit breaker limit for automated standby creation (default: 2)
    - SESSION_CODE_TIMEOUT: Timeout for automated login code extraction (seconds, default: 90)
    """
    max_creations_per_24h: int = _env_int("SESSION_MAX_CREATIONS_24H", 2)
    probe_interval_s: int = _env_int("SESSION_PROBE_INTERVAL", 0)  # Deprecated - standby is COLD
    code_timeout_s: float = _env_float("SESSION_CODE_TIMEOUT", 90.0)


class SessionRotator:
    """
    Handles session rotation for one account (MANDATORY v3.2.15+).

    Injected as `recovery_hook` into AccountReconnector.
    Also provides `ensure_standby()` called at account startup.

    Standby is COLD (offline) — no periodic probe loop.
    Probe only runs on-demand in recover() or manual CLI.
    """

    def __init__(
        self,
        cfg: AccountConfig,
        store: SessionStore,
        ac: "AccountClient",
        breaker: "CreationBreaker",
        notifier: "Notifier",
        rotation_config: SessionRotatorConfig,
        health_monitor: "HealthMonitor | None" = None,
        reconnector: "AccountReconnector | None" = None,
    ) -> None:
        self._cfg = cfg
        self._store = store
        self._ac = ac
        self._breaker = breaker
        self._notifier = notifier
        self._rot_config = rotation_config
        self._lock = asyncio.Lock()
        self._standby_creation_task: Optional[asyncio.Task] = None
        self._health_monitor = health_monitor
        self._reconnector = reconnector
        # _probe_task REMOVED v3.2.15 - no periodic probe loop (standby is COLD)

    def _get_active_client(self):
        """Get the best available active client for code retrieval.
        Priority: 1. Active session's client (_ac.client) 2. Reconnector's client (_reconnector._ac.client)
        """
        # Try active session's client first
        if self._ac.client and self._ac.client.is_connected():
            return self._ac.client
        # Fallback to reconnector's client (may have newer session after failover)
        if self._reconnector and self._reconnector._ac.client and self._reconnector._ac.client.is_connected():
            return self._reconnector._ac.client
        return None

    # ── Hook API (called by AccountReconnector) ──────────────────────────────

    async def recover(self, exc: BaseException) -> RecoveryResult:
        """
        Recovery hook called by AccountReconnector on auth loss.

        This is the ADR-3 hook entry point. Called from _attempt_connect()
        on the `not authorized` branch and `AuthKeyError` branch.

        Strategy for IP change scenarios (v3.2.15+):
        1. For IP-change related auth loss (REVOKED, UNREGISTERED, OTHER), wait 60s before failover
           AuthKeyDuplicatedError (DUPLICATED) is a session conflict, NOT an IP change — failover immediately.
        2. Check standby cache FIRST — if recently healthy (≤ 5 min), promote immediately without wait.
        3. After wait (if needed), probe standby — if healthy, promote it
        4. If standby dead, try emergency standby creation (breaker bypass)
        5. Returns RECOVERED if failover succeeded, UNRECOVERABLE if no recovery possible.
        """
        kind = self._classify(exc)
        log.info("[Account%d] SessionRotator.recover: kind=%s", self._cfg.index, kind.name)

        if kind == AuthLossKind.BANNED:
            log.error("[Account%d] Account banned/deactivated — no auto-recovery", self._cfg.index)
            await self._notifier.alert(
                self._cfg.index,
                "🚫 Account banned or deactivated. Manual intervention required.",
                chat_id=self._cfg.two_fa.user_id if self._cfg.two_fa else None,
            )
            return RecoveryResult.UNRECOVERABLE

        # Load sessions FIRST (outside lock) to check standby cache
        doc = await self._store.load()
        if doc is None or doc.standby is None:
            log.warning("[Account%d] No standby session available for failover", self._cfg.index)
            return await self._emergency_create_standby()

        # Check if standby was recently probed (≤ 5 min) — trust it and promote IMMEDIATELY
        standby_recently_healthy = False
        if doc.standby and doc.standby.last_probe_ok:
            try:
                last_probe = datetime.fromisoformat(doc.standby.last_probe_ok.replace("Z", "+00:00"))
                if (datetime.now(timezone.utc) - last_probe).total_seconds() <= 300:  # 5 minutes
                    standby_recently_healthy = True
                    log.info("[Account%d] Standby probed %.0fs ago — promoting immediately without wait",
                             self._cfg.index, (datetime.now(timezone.utc) - last_probe).total_seconds())
            except Exception:
                pass

        if standby_recently_healthy:
            # Standby is fresh and healthy — promote IMMEDIATELY (no wait, no probe)
            async with _coordination_lock:
                async with self._lock:
                    new_doc = await self._store.swap_roles(reason=kind.name)
                    self._ac.use_session_string(new_doc.active.string)
                    if self._health_monitor:
                        await self._health_monitor.update()
                    self._schedule_standby_creation()
                    log.info("[Account%d] Failover to standby succeeded (cached healthy)", self._cfg.index)
                    await self._notifier.alert(
                        self._cfg.index,
                        f"🔄 Session rotated ({kind.name}). Standby promoted from cache.",
                        chat_id=self._cfg.two_fa.user_id if self._cfg.two_fa else None,
                    )
                    return RecoveryResult.RECOVERED

        # For DUPLICATED: it's a session conflict, not IP change — failover IMMEDIATELY without 60s wait
        # For REVOKED, UNREGISTERED, OTHER: these CAN indicate IP change — wait 60s
        needs_ip_wait = kind in (AuthLossKind.REVOKED, AuthLossKind.UNREGISTERED, AuthLossKind.OTHER)

        if needs_ip_wait:
            log.info("[Account%d] Auth loss (kind=%s) — waiting 60s for IP change resilience", self._cfg.index, kind.name)
            await asyncio.sleep(60)
        else:
            log.info("[Account%d] Auth loss (kind=%s) — immediate failover (session conflict, not IP change)", self._cfg.index, kind.name)

        # Now probe the standby and promote if healthy
        async with _coordination_lock:
            async with self._lock:
                # Reload doc in case it changed during wait
                doc = await self._store.load()
                if doc is None or doc.standby is None:
                    log.warning("[Account%d] No standby session available after wait", self._cfg.index)
                    return await self._emergency_create_standby()

<<<<<<< HEAD
                # Get expected user ID BEFORE probing (active may be disconnected)
                expected_user_id = 0
                if doc.active and doc.active.string:
                    # We have the active session string, we could probe it but active is likely disconnected
                    # Instead, use the last known good user ID from health.json or cached
                    pass  # We'll rely on the standby having the correct user if it was created properly
                    # For failover, we trust the standby was created for the correct account

                # Probe the standby with expected user ID from active session cache if available
                cached_user_id = await self._get_my_id()  # This may return 0 if active is disconnected
                # For failover, we accept any valid authorized session as the standby was created for this account
                if await self._probe(doc.standby.string, expected_user_id=cached_user_id if cached_user_id else None):
=======
                # Probe the standby with expected user ID from active session
                expected_user_id = 0
                if doc.active:
                    try:
                        active_client = self._get_active_client()
                        if active_client and active_client.is_connected():
                            me = await active_client.get_me()
                            expected_user_id = me.id
                    except Exception:
                        pass
                if await self._probe(doc.standby.string, expected_user_id=expected_user_id):
>>>>>>> 2206fc129ef591be658d9f59ea9000a7134bdf2b
                    # Standby survived! Promote it
                    new_doc = await self._store.swap_roles(reason=kind.name, coord_lock=_coordination_lock)
                    self._ac.use_session_string(new_doc.active.string)
                    if self._health_monitor:
                        await self._health_monitor.update()
                    self._schedule_standby_creation()
                    log.info("[Account%d] Failover to standby succeeded after probe", self._cfg.index)
                    await self._notifier.alert(
                        self._cfg.index,
                        f"🔄 Session rotated ({kind.name}). Standby promoted after probe.",
                        chat_id=self._cfg.two_fa.user_id if self._cfg.two_fa else None,
                    )
                    return RecoveryResult.RECOVERED

                log.error("[Account%d] Standby session probe failed", self._cfg.index)
<<<<<<< HEAD
                # Deadlock fix: caller (recover) already holds _coordination_lock
                await self._store.mark("standby", "failed", coord_lock=None)
=======
                await self._store.mark("standby", "failed", coord_lock=_coordination_lock)
>>>>>>> 2206fc129ef591be658d9f59ea9000a7134bdf2b
                await self._notifier.alert(
                    self._cfg.index,
                    "⚠️ Standby probe failed. Attempting emergency creation.",
                    chat_id=self._cfg.two_fa.user_id if self._cfg.two_fa else None,
                )
                return await self._emergency_create_standby()

    async def _emergency_create_standby(self) -> RecoveryResult:
        """
        Emergency standby creation with breaker bypass for unrecoverable scenarios.

        Used when both active and standby are dead (e.g., after IP change revoked all sessions).
        Bypasses the normal breaker limits but enforces a cooldown to prevent abuse.
        """
        log.warning("[Account%d] Emergency standby creation initiated (breaker bypass)", self._cfg.index)
        await self._notifier.alert(
            self._cfg.index,
            "🚨 Emergency standby creation started — breaker bypassed.",
            chat_id=self._cfg.two_fa.user_id if self._cfg.two_fa else None,
        )

        try:
            # Create new session without breaker check
            session_string = await self._create_session_via_telethon_bypass(two_fa_password=self._cfg.two_fa.password if self._cfg.two_fa else "")

            # Verify the new session
<<<<<<< HEAD
            if not await self._probe(session_string, expected_user_id=None):
=======
            if not await self._probe(session_string):
>>>>>>> 2206fc129ef591be658d9f59ea9000a7134bdf2b
                log.error("[Account%d] Emergency session probe failed", self._cfg.index)
                await self._notifier.alert(
                    self._cfg.index,
                    "❌ Emergency session created but probe failed.",
                    chat_id=self._cfg.two_fa.user_id if self._cfg.two_fa else None,
                )
                return RecoveryResult.UNRECOVERABLE

            # Store as new active (no standby to promote)
            now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            new_doc = SessionsDoc(
                schema=1,
                active=SessionSlot(slot="A", string=session_string, created_at=now_iso, status="healthy", last_probe_ok=now_iso),
                standby=None,
                rotation_count=0,
                last_rotation=now_iso,
                breaker=self._breaker.get_state(),
            )
            await self._store._atomic_write(new_doc)
            self._ac.use_session_string(session_string)

            # Update breaker state (record creation but don't enforce limit immediately)
            await self._breaker.record_creation()
<<<<<<< HEAD
            # Deadlock fix: caller (recover) already holds _coordination_lock
            await self._store.save_breaker(self._breaker.get_state(), coord_lock=None)
=======
            await self._store.save_breaker(self._breaker.get_state(), coord_lock=_coordination_lock)
>>>>>>> 2206fc129ef591be658d9f59ea9000a7134bdf2b

            if self._health_monitor:
                await self._health_monitor.update()

            # Schedule background standby creation (normal breaker-gated)
            self._schedule_standby_creation()

            log.info("[Account%d] Emergency standby creation succeeded — new session active", self._cfg.index)
            await self._notifier.alert(
                self._cfg.index,
                "✅ Emergency session created and verified. Project running again.",
                chat_id=self._cfg.two_fa.user_id if self._cfg.two_fa else None,
            )
            return RecoveryResult.RECOVERED

        except Exception as exc:
            log.error("[Account%d] Emergency standby creation failed: %s", self._cfg.index, exc)
            await self._notifier.alert(
                self._cfg.index,
                f"❌ Emergency creation failed: {exc}",
                chat_id=self._cfg.two_fa.user_id if self._cfg.two_fa else None,
            )
            return RecoveryResult.UNRECOVERABLE

    async def _create_session_via_telethon_bypass(self, two_fa_password: str | None) -> str:
        """
        Create a new StringSession bypassing breaker checks.
        Same as _create_session_via_telethon but without breaker gating.
        """
        from telethon import TelegramClient
        from telethon.network.connection import ConnectionTcpAbridged
        from telethon import errors as tl_errors
        from Userbot.config.loader import load_connection_settings
        from Userbot.config.models import Paths
        from Userbot.core.connection_selector import connection_mode_kwargs

        session = StringSession()
        conn = load_connection_settings(Paths.from_base(self._cfg.account_dir.parent.parent))

        kwargs = {"connection": ConnectionTcpAbridged}
        kwargs.update(connection_mode_kwargs(conn, default_connection=ConnectionTcpAbridged))

        client = TelegramClient(
            session,
            self._cfg.api_id,
            self._cfg.api_hash,
            **kwargs,
        )

        try:
            await asyncio.wait_for(client.connect(), timeout=30.0)

            sent_code = await asyncio.wait_for(
                client(SendCodeRequest(
                    phone_number=self._cfg.phone,
                    api_id=self._cfg.api_id,
                    api_hash=self._cfg.api_hash,
                    settings=CodeSettings(allow_flashcall=False, current_number=False),
                )),
                timeout=self._rot_config.code_timeout_s,
            )

            phone_code_hash = sent_code.phone_code_hash
            log.info(f"[Account{self._cfg.index}] Emergency: Code sent, type={sent_code.type}, hash={phone_code_hash[:8]}...")

            # Try to retrieve code via Active Session (ONLY strategy)
            code = await self._retrieve_code(timeout=self._rot_config.code_timeout_s)

            if code is None:
                raise RuntimeError(
                    f"Automated code retrieval failed (active session not available or timeout). "
                    f"Code sent to {self._cfg.phone} via Telegram (42777). "
                    f"Use CLI 'Re-login' (option 2) for manual creation with code entry."
                )

            try:
                await asyncio.wait_for(
                    client(SignInRequest(
                        phone_number=self._cfg.phone,
                        phone_code_hash=phone_code_hash,
                        phone_code=code,
                    )),
                    timeout=self._rot_config.code_timeout_s,
                )
            except tl_errors.SessionPasswordNeededError:
                if two_fa_password:
                    log.info(f"[Account{self._cfg.index}] Emergency: Using 2FA password for sign in")
                    await asyncio.wait_for(
                        client.sign_in(password=two_fa_password),
                        timeout=self._rot_config.code_timeout_s,
                    )
                else:
                    raise RuntimeError("2FA required but no password available")

            session_string = StringSession.save(client.session)
            return session_string

        finally:
            if client.is_connected():
                await client.disconnect()

    # ── Standby Management ───────────────────────────────────────────────────

    async def ensure_standby(self) -> bool:
        """
        Called at account startup (from composition_root).
        Ensures both active and standby sessions exist and are healthy.
        Standby MUST be a different session (different auth key) from active.
        If standby is missing, same as active, or unhealthy, creates a new one (breaker-gated, non-blocking).
        Standby is COLD — no periodic probe, only on-demand in recover() or manual CLI.

        Returns:
<<<<<<< HEAD
            True if standby was verified healthy (or already exists and is healthy), False otherwise.
            Caller can use this to delay startup notification until standby is confirmed.
=======
            True if standby is verified healthy, False if standby creation is in progress.
>>>>>>> 2206fc129ef591be658d9f59ea9000a7134bdf2b
        """
        # Rotation is ALWAYS enabled (mandatory v3.2.15+) — no enabled check needed

        # Use coordination lock to prevent race with recover()
        async with _coordination_lock:
            doc = await self._store.load()
            if doc is None:
                log.warning("[Account%d] No sessions.json yet; standby creation deferred", self._cfg.index)
                return False

            # Check active session exists and is healthy
            if doc.active is None:
                log.warning("[Account%d] No active session found; standby creation deferred", self._cfg.index)
                return False

            # Verify active session is authorized (needed for code retrieval) - use EXISTING connected client
            log.info("[Account%d] Verifying active session for standby creation...", self._cfg.index)
            active_healthy = False
<<<<<<< HEAD
=======
            expected_user_id = 0
>>>>>>> 2206fc129ef591be658d9f59ea9000a7134bdf2b
            if self._ac.client and self._ac.client.is_connected():
                try:
                    me = await self._ac.client.get_me()
                    if me.id == (await self._get_my_id()):
                        active_healthy = True
<<<<<<< HEAD
=======
                        expected_user_id = me.id
>>>>>>> 2206fc129ef591be658d9f59ea9000a7134bdf2b
                        log.debug("[Account%d] Active session healthy (using existing client)", self._cfg.index)
                    else:
                        log.warning("[Account%d] Active session belongs to different user!", self._cfg.index)
                except Exception as exc:
                    log.warning("[Account%d] Active session probe failed via existing client: %s", self._cfg.index, exc)

            if not active_healthy:
                # Fallback: no connected client or probe failed, probe with new connection
<<<<<<< HEAD
                # Use cached user ID from active session
                cached_id = await self._get_my_id()
                active_healthy = await self._probe(doc.active.string, expected_user_id=cached_id if cached_id else None)
=======
                active_healthy = await self._probe(doc.active.string)
>>>>>>> 2206fc129ef591be658d9f59ea9000a7134bdf2b
                if not active_healthy:
                    log.warning("[Account%d] Active session is not authorized; cannot create standby until active is fixed (manual re-login)", self._cfg.index)
                    await self._store.mark("active", "failed")
                    return False

            # Active is healthy - mark it as such (coord_lock=None since _coordination_lock already held)
            await self._store.mark("active", "healthy", coord_lock=None)

            # If standby exists, verify it's a DIFFERENT session from active AND healthy
            if doc.standby is not None:
                # Check if standby is same as active (same auth key = not a real backup)
                if doc.standby.string == doc.active.string:
                    log.warning("[Account%d] Standby is same as active session (same auth key) — not a valid backup", self._cfg.index)
                    await self._store.mark("standby", "failed", coord_lock=None)
                    # Fall through to create new standby
                else:
                    # Probe the standby to ensure it's healthy
                    log.info("[Account%d] Existing standby found (slot=%s), verifying health...", self._cfg.index, doc.standby.slot)
<<<<<<< HEAD
                    cached_id = await self._get_my_id()
                    if await self._probe(doc.standby.string, expected_user_id=cached_id if cached_id else None):
=======
                    if await self._probe(doc.standby.string, expected_user_id=expected_user_id):
>>>>>>> 2206fc129ef591be658d9f59ea9000a7134bdf2b
                        # Mark as healthy in sessions.json
                        await self._store.mark("standby", "healthy", coord_lock=None)
                        log.info("[Account%d] Standby session verified healthy", self._cfg.index)
                        if self._health_monitor:
                            await self._health_monitor.update()
                        return True
                    else:
                        log.warning("[Account%d] Standby session probe failed, marking as failed and creating new one", self._cfg.index)
                        await self._store.mark("standby", "failed", coord_lock=None)
                        # Fall through to create new standby

            # No standby, same as active, or unhealthy — schedule creation
            log.info("[Account%d] No healthy standby session; scheduling creation", self._cfg.index)
            self._schedule_standby_creation()
            return False

    async def _probe(self, session_string: str, expected_user_id: int | None = None) -> bool:
        """
        Probe a session string: connect, verify authorized, get_me, disconnect.
        Uses the SAME connection settings as the active session (DC ID, connection mode)
        to avoid false negatives from DC mismatch during IP changes.
        Returns True if healthy.

        Args:
<<<<<<< HEAD
            session_string: The StringSession to probe
            expected_user_id: Expected user ID for validation. If None, uses cached ID from active session.
                             This avoids the bug where _get_my_id() returns 0 when active is disconnected.
=======
            session_string: The session string to probe
            expected_user_id: Expected user ID to verify against. If 0, uses active client's user ID.
>>>>>>> 2206fc129ef591be658d9f59ea9000a7134bdf2b
        """
        client = None
        try:
            from Userbot.config.loader import load_connection_settings
            from Userbot.config.models import Paths
            from Userbot.core.connection_selector import connection_mode_kwargs
            from telethon import TelegramClient
            from telethon.network.connection import ConnectionTcpAbridged

            # Build a temporary client with the session string
            # Use SAME connection settings as active client (via _ac which has current connection)
            session = StringSession(session_string)
            conn = load_connection_settings(Paths.from_base(self._cfg.account_dir.parent.parent))

            kwargs = {"connection": ConnectionTcpAbridged}
            kwargs.update(connection_mode_kwargs(conn, default_connection=ConnectionTcpAbridged))

            client = TelegramClient(
                session,
                self._cfg.api_id,
                self._cfg.api_hash,
                **kwargs,
            )

            # Use 30s timeout like CLI for Cloudflare WebSocket connections
            await asyncio.wait_for(client.connect(), timeout=30.0)
            authorized = await asyncio.wait_for(client.is_user_authorized(), timeout=10.0)
            if not authorized:
                return False

            me = await asyncio.wait_for(client.get_me(), timeout=10.0)
<<<<<<< HEAD
            # Verify it's the same user - use passed expected_user_id or cached ID
            if expected_user_id is not None and me.id != expected_user_id:
                log.warning("[Account%d] Standby session belongs to different user! (expected=%d, got=%d)",
                           self._cfg.index, expected_user_id, me.id)
=======
            # Verify it's the same user
            if expected_user_id is None:
                expected_user_id = await self._get_my_id()
            if me.id != expected_user_id:
                log.warning("[Account%d] Standby session belongs to different user!", self._cfg.index)
>>>>>>> 2206fc129ef591be658d9f59ea9000a7134bdf2b
                return False

            # Also verify auth key is different from active session (string comparison is not enough)
            # We do this by comparing the auth_key directly via the client's session
            # But since we only have the string, we can't easily compare auth_keys here
            # The check in ensure_standby() handles string equality; this probe verifies it works
            log.debug("[Account%d] Standby probe OK (user=%s)", self._cfg.index, me.id)
            return True

        except Exception as exc:
            log.warning("[Account%d] Standby probe failed: %s", self._cfg.index, exc)
            return False
        finally:
            if client and client.is_connected():
                try:
                    await client.disconnect()
                except Exception:
                    pass
<<<<<<< HEAD
=======
            return False
        finally:
            if client and client.is_connected():
                try:
                    await client.disconnect()
                except Exception:
                    pass
>>>>>>> 2206fc129ef591be658d9f59ea9000a7134bdf2b

    async def _get_my_id(self) -> int:
        """Get the expected user ID from the current active client."""
        if self._ac.client and self._ac.client.is_connected():
            try:
                me = await self._ac.client.get_me()
                return me.id
            except Exception:
                pass
        return 0

    def _schedule_standby_creation(self) -> None:
        """Schedule background standby creation (breaker-gated)."""
        if self._standby_creation_task and not self._standby_creation_task.done():
            return  # Already scheduled

        self._standby_creation_task = asyncio.create_task(
            self._background_create_standby(),
            name=f"create_standby_a{self._cfg.index}",
        )

    async def _background_create_standby(self) -> None:
        """Background task to create a new standby session."""
        try:
            await self._create_standby()
        except Exception as exc:
            log.error("[Account%d] Standby creation failed: %s", self._cfg.index, exc)
        finally:
            self._standby_creation_task = None


    async def _create_standby(self, code_timeout_override: float | None = None) -> str:
        """
        Automated standby creation with breaker, 2FA, and notifier (v3.2.15+).

        Algorithm:
        1. Check breaker — if open, wait for half-open probe window
        2. Get 2FA password from config (plaintext in account.json)
        3. Create new session via Telethon with automated code retrieval (Active Session)
        4. Verify the new session works
        5. Store as standby in SessionStore
        6. Record creation in breaker
        7. Alert via notifier
        8. Update health monitor

        Args:
            code_timeout_override: Optional timeout override for background creation.
                                   If not provided, uses self._rot_config.code_timeout_s.
        """
        # Rotation is ALWAYS enabled (mandatory v3.2.15+) — no enabled check needed

        # Use override if provided, else config value
        code_timeout = code_timeout_override if code_timeout_override is not None else self._rot_config.code_timeout_s

        # 1. Check breaker
        can_create = await self._breaker.can_create()
        if not can_create:
            state = self._breaker.get_state()
            if state.state == "open" and state.open_until:
                wait_seconds = (
                    datetime.fromisoformat(state.open_until.replace("Z", "+00:00")) - datetime.now(timezone.utc)
                ).total_seconds()
                log.info(
                    "[Account%d] CreationBreaker OPEN — waiting %.0fs for half-open probe",
                    self._cfg.index, wait_seconds,
                )
                await asyncio.sleep(max(1, wait_seconds))
                # Re-check after wait
                can_create = await self._breaker.can_create()
                if not can_create:
                    raise RuntimeError("Breaker still open after wait")

        # 2. Get 2FA password from config (plaintext storage for automation)
        two_fa_password = self._cfg.two_fa.password if self._cfg.two_fa else ""
        if two_fa_password:
            log.info("[Account%d] 2FA password loaded from config for automated standby creation", self._cfg.index)
        else:
            log.warning("[Account%d] No 2FA password available - standby creation will fail if 2FA required", self._cfg.index)

        # 3. Create new session via Telethon
        log.info("[Account%d] Creating new standby session...", self._cfg.index)
        await self._notifier.alert(
            self._cfg.index,
            "🔄 Creating new standby session...",
            chat_id=self._cfg.two_fa.user_id if self._cfg.two_fa else None,
        )

        try:
            session_string = await self._create_session_via_telethon(two_fa_password, code_timeout)
        except Exception as exc:
            log.error("[Account%d] Failed to create session: %s", self._cfg.index, exc)
            await self._breaker.record_failure()
            await self._notifier.alert(
                self._cfg.index,
                f"❌ Standby creation failed: {exc}",
                chat_id=self._cfg.two_fa.user_id if self._cfg.two_fa else None,
            )
            raise

        # 4. Verify the new session
<<<<<<< HEAD
        if not await self._probe(session_string, expected_user_id=None):
=======
        if not await self._probe(session_string):
>>>>>>> 2206fc129ef591be658d9f59ea9000a7134bdf2b
            log.error("[Account%d] New session probe failed", self._cfg.index)
            await self._breaker.record_failure()
            await self._notifier.alert(
                self._cfg.index,
                "❌ New session created but probe failed.",
                chat_id=self._cfg.two_fa.user_id if self._cfg.two_fa else None,
            )
            raise RuntimeError("New session probe failed")

        # 5. Store as standby (coord_lock passed explicitly)
        await self._store.set_standby(session_string, coord_lock=_coordination_lock)
        await self._store.mark("standby", "healthy", coord_lock=_coordination_lock)

        # 6. Record in breaker
        await self._breaker.record_creation()

        # 7. Save breaker state (coord_lock passed explicitly)
        await self._store.save_breaker(self._breaker.get_state(), coord_lock=_coordination_lock)

        # 8. Update health monitor
        if self._health_monitor:
            await self._health_monitor.update()

        log.info("[Account%d] Standby session created and verified", self._cfg.index)
        await self._notifier.alert(
            self._cfg.index,
            "✅ Standby session created and verified.",
            chat_id=self._cfg.two_fa.user_id if self._cfg.two_fa else None,
        )
        return session_string

    async def _create_session_via_telethon(self, two_fa_password: str | None, code_timeout: float | None = None) -> str:
        """
        Create a new StringSession using Telethon with automated code retrieval.

        Strategy (v3.2.15+):
        1. Active Session only (reads from 42777 via existing healthy client)
        2. If automated retrieval fails, raise error for manual CLI creation

        Returns the StringSession string.
        """
        # Use override if provided, else config value
        code_timeout = code_timeout if code_timeout is not None else self._rot_config.code_timeout_s
        from telethon import TelegramClient
        from telethon.network.connection import ConnectionTcpAbridged
        from telethon import errors as tl_errors
        from Userbot.config.loader import load_connection_settings
        from Userbot.config.models import Paths
        from Userbot.core.connection_selector import connection_mode_kwargs

        # Use Abridged connection for login (same as cli.py)
        session = StringSession()
        conn = load_connection_settings(Paths.from_base(self._cfg.account_dir.parent.parent))

        kwargs = {"connection": ConnectionTcpAbridged}
        kwargs.update(connection_mode_kwargs(conn, default_connection=ConnectionTcpAbridged))

        client = TelegramClient(
            session,
            self._cfg.api_id,
            self._cfg.api_hash,
            **kwargs,
        )

        try:
            # Use 30s timeout like CLI for Cloudflare WebSocket connections
            await asyncio.wait_for(client.connect(), timeout=30.0)

            # Send code request
            sent_code = await asyncio.wait_for(
                client(SendCodeRequest(
                    phone_number=self._cfg.phone,
                    api_id=self._cfg.api_id,
                    api_hash=self._cfg.api_hash,
                    settings=CodeSettings(allow_flashcall=False, current_number=False),
                )),
                timeout=code_timeout,
            )

            phone_code_hash = sent_code.phone_code_hash
            log.info(f"[Account{self._cfg.index}] Code sent, type={sent_code.type}, hash={phone_code_hash[:8]}...")

            # Debug: log the SentCodeType for troubleshooting
            from telethon.tl.types.auth import SentCodeTypeApp, SentCodeTypeSms, SentCodeTypeFlashCall
            if isinstance(sent_code.type, SentCodeTypeApp):
                log.info(f"[Account{self._cfg.index}] Code sent via Telegram App (check 777000)")
            elif isinstance(sent_code.type, SentCodeTypeSms):
                log.info(f"[Account{self._cfg.index}] Code sent via SMS")
            elif isinstance(sent_code.type, SentCodeTypeFlashCall):
                log.info(f"[Account{self._cfg.index}] Code sent via Flash Call")
            else:
                log.info(f"[Account{self._cfg.index}] Code sent via unknown type: {type(sent_code.type).__name__}")

            # Try to retrieve code via Active Session (ONLY strategy)
            code = await self._retrieve_code(timeout=self._rot_config.code_timeout_s)

            if code is None:
                # Fallback: raise error for manual CLI creation
                raise RuntimeError(
                    f"Automated code retrieval failed (active session not available or timeout). "
                    f"Code sent to {self._cfg.phone} via Telegram (42777). "
                    f"Use CLI 'Re-login' (option 2) for manual creation with code entry."
                )

            # Sign in with the retrieved code
            try:
                await asyncio.wait_for(
                    client(SignInRequest(
                        phone_number=self._cfg.phone,
                        phone_code_hash=phone_code_hash,
                        phone_code=code,
                    )),
                    timeout=code_timeout,
                )
            except tl_errors.SessionPasswordNeededError:
                # 2FA required - use the decrypted 2FA password from vault via high-level sign_in
                if two_fa_password:
                    log.info(f"[Account{self._cfg.index}] Using decrypted 2FA password for sign in")
                    await asyncio.wait_for(
                        client.sign_in(password=two_fa_password),
                        timeout=code_timeout,
                    )
                else:
                    raise RuntimeError("2FA required but no password available (automated decryption failed or not configured)")

            # Get the string session
            session_string = StringSession.save(client.session)
            return session_string

        finally:
            if client.is_connected():
                await client.disconnect()

    async def _retrieve_code(self, timeout: float) -> str | None:
        """
        Retrieve login code using Active Session strategy (ONLY strategy v3.2.15+).
        Reads directly from 42777 (Iran/region) via existing healthy client.
        Bot API and SMS API strategies REMOVED — no external dependencies.
        Returns None if not found (fallback to manual CLI creation).
        """
        # Active Session (primary, free, instant) - reads from 42777
        code = await self._retrieve_code_via_active_session(timeout)
        if code:
            return code

        return None

    async def _retrieve_code_via_active_session(self, timeout: float) -> str | None:
        """
        Read login code directly from the ACTIVE session (already connected).

        Uses the existing healthy client to fetch messages from Telegram code senders.
        Checks both 42777 (Iran/region) and 777000 (global official) since
        Telegram may send via SentCodeTypeApp (to 777000) or via SMS/42777.
        Resolves entities first to get correct access_hash for service accounts.
        No external bot, no SMS API needed.

        Falls back to reconnector's client if active session's client is not available
        (e.g., during failover when active session has just died).

        Returns the extracted code string, or None if not found.
        """
        # Get best available client (active session or reconnector's client after failover)
        active_client = self._get_active_client()
        if not active_client:
            log.debug(f"[Account{self._cfg.index}] No active client available for code retrieval")
            return None

        import re
        code_pattern = re.compile(r'\b(\d{5})\b')
        start_time = time.time()

        # Resolve service account peers to get correct access_hash
        # Service accounts (777000, 42777) need proper InputPeer from get_entity
        sender_peers = []
        for user_id in (42777, 777000):
            try:
                entity = await active_client.get_entity(user_id)
                sender_peers.append(entity)
                log.debug(f"[Account{self._cfg.index}] Resolved service account {user_id}: {type(entity).__name__}")
            except Exception as exc:
                log.debug(f"[Account{self._cfg.index}] Failed to resolve service account {user_id}: {exc}")

        if not sender_peers:
            log.warning(f"[Account{self._cfg.index}] No service accounts resolved for code retrieval")
            return None

        try:
            while time.time() - start_time < timeout:
                for peer in sender_peers:
                    try:
                        messages = await active_client.get_messages(peer, limit=10)
                        for msg in messages:
                            if hasattr(msg, 'message') and msg.message:
                                match = code_pattern.search(msg.message)
                                if match:
                                    code = match.group(1)
                                    log.info(f"[Account{self._cfg.index}] Retrieved code via active session from {peer.user_id if hasattr(peer, 'user_id') else peer}: {code}")
                                    return code
                    except Exception as exc:
                        log.debug(f"[Account{self._cfg.index}] Failed to read from peer: {exc}")
                        continue

                await asyncio.sleep(1)  # Poll every second

            log.warning(f"[Account{self._cfg.index}] Active session code retrieval timeout ({timeout}s)")
            return None

        except Exception as exc:
            log.warning(f"[Account{self._cfg.index}] Active session code read failed: {exc}")
            return None

    async def _create_standby_background(self) -> None:
        """
        Fire-and-forget standby creation for non-blocking setup.
        Runs in background, logs result but doesn't block caller.
        Uses a local timeout override instead of mutating frozen config.
        """
        # Use shorter timeout for background creation (local variable, not mutating config)
        background_timeout = min(self._rot_config.code_timeout_s, 30.0)
        try:
            # Pass timeout explicitly to _create_standby
            await self._create_standby(code_timeout_override=background_timeout)
        except Exception as exc:
            log.warning(f"[Account{self._cfg.index}] Background standby creation failed: {exc}")


    # ── Helpers ────────────────────────────────────────────────────────────────

    def _classify(self, exc: BaseException) -> AuthLossKind:
        """Classify the auth loss exception."""
        from telethon import errors as tl_errors

        if isinstance(exc, tl_errors.AuthKeyDuplicatedError):
            return AuthLossKind.DUPLICATED
        if isinstance(exc, tl_errors.SessionRevokedError):
            return AuthLossKind.REVOKED
        if isinstance(exc, tl_errors.AuthKeyUnregisteredError):
            return AuthLossKind.UNREGISTERED
        if isinstance(exc, (tl_errors.UserDeactivatedError, tl_errors.UserDeactivatedBanError, tl_errors.PhoneNumberBannedError)):
            return AuthLossKind.BANNED
        if isinstance(exc, tl_errors.AuthKeyError):
            return AuthLossKind.OTHER
        return AuthLossKind.OTHER


__all__ = [
    "SessionRotator",
    "SessionRotatorConfig",
    "AuthLossKind",
    "RecoveryResult",
]