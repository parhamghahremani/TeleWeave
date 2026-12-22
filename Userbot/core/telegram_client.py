"""
Userbot/core/telegram_client.py  (was core/client.py)
════════════════════════════════════════════════════════════════
TelegramClient Factory

Builds TelegramClient instances for each account. v3.2.7 adds the
system-wide connection-mode selection: "direct" (default, the exact
pre-3.2.7 behavior), "socks5" (native Telethon proxy), and "cf"
(MTProto over WebSocket via Telegram's Cloudflare-fronted web
endpoints / a personal CF Worker). The mode is one system-wide
ConnectionSettings shared by every account and by the login/verify
clients in account_management/cli.py — never per-account. Selection
lives in core/connection_selector.py; this file only passes the
chosen transport through to Telethon.

Client tuning (applied to all accounts):
• flood_sleep_threshold=0.5 — FloodWaits longer than this raise instead of auto-sleeping
• request_retries=3         — resilience against transient network errors
• retry_delay=1.0           — delay between retries
• catch_up=True             — fetch missed updates on reconnect
• auto_reconnect=False      — let our reconnector own reconnection
• device_model="Userbot"    — custom device identification

Optimized for Termux (Android) and Windows environments.

Public API:
    AccountClient(cfg, conn) → client factory wrapper
        .build()        → TelegramClient (first build)
        .rebuild()      → TelegramClient (rebuild after disconnect)
        .client         → current TelegramClient instance
        .cfg            → AccountConfig
        .conn           → ConnectionSettings

Tuning environment variables (TELEGRAM_FLOOD_SLEEP_THRESHOLD,
TELEGRAM_REQUEST_RETRIES, TELEGRAM_RETRY_DELAY, TELEGRAM_REQUEST_TIMEOUT,
TELEGRAM_DEVICE_MODEL) are read when a client is BUILT, not only at import:
this module is imported before the .env file has been loaded, so values
that exist only in .env used to be ignored. The module-level constants
below remain the defaults (and are what a test can monkeypatch).
SYSTEM_VERSION/APP_VERSION import the single canonical `Userbot.__version__`.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import os

from telethon import TelegramClient
from telethon.network.connection import ConnectionTcpFull
from telethon.sessions import StringSession

from Userbot import __version__ as _BOT_VERSION
from Userbot.config.models import AccountConfig, ConnectionSettings
from Userbot.core.connection_selector import connection_mode_kwargs
from Userbot.core.connection_manager import get_connection_manager, compute_auth_key_fingerprint
from Userbot.core.logging_setup import get_logger

# Environment helpers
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


def _env_str(key: str, default: str) -> str:
    """Read *key* from the environment as a stripped string, or *default*."""
    return (os.environ.get(key, default) or default).strip()


log = get_logger(__name__)


def _is_valid_string_session(value) -> bool:
    """True if *value* parses as a Telethon StringSession.

    Telethon's decoder raises assorted types for a damaged string
    (ValueError, binascii.Error, struct.error …), so any exception means
    "not a usable string session".
    """
    if not value or not isinstance(value, str):
        return False
    try:
        StringSession(value)
        return True
    except Exception:
        return False


# ── Client tuning constants ──────────────────────────────────────────────────

#: Telethon sleeps and retries automatically when Telegram answers FLOOD_WAIT
#: for at most this many seconds; longer waits raise FloodWaitError to the
#: caller. A small value therefore means "almost never auto-sleep" (it is NOT
#: proactive throttling).
FLOOD_SLEEP_THRESHOLD: float = _env_float("TELEGRAM_FLOOD_SLEEP_THRESHOLD", 0.5)

#: Number of automatic retries on transient network failures.
#: Increased to 3 for better resilience on mobile networks (Termux).
REQUEST_RETRIES: int = _env_int("TELEGRAM_REQUEST_RETRIES", 3)

#: Seconds to wait between retries.
RETRY_DELAY: float = _env_float("TELEGRAM_RETRY_DELAY", 1.0)

#: Timeout for individual requests in seconds.
REQUEST_TIMEOUT: float = _env_float("TELEGRAM_REQUEST_TIMEOUT", 15.0)

#: Custom device model shown in Telegram's "Active Sessions" list.
DEVICE_MODEL: str = _env_str("TELEGRAM_DEVICE_MODEL", "Userbot")

#: Custom system version shown in Telegram's "Active Sessions" list.
#: Read from the single canonical userbot.__version__.
SYSTEM_VERSION: str = _BOT_VERSION

#: Custom app version shown in Telegram's "Active Sessions" list.
APP_VERSION: str = _BOT_VERSION

#: Fetch missed updates on reconnect.
CATCH_UP: bool = True


def _tuning() -> dict:
    """Effective tuning values: environment (read NOW) over the module defaults above."""
    return {
        "flood_sleep_threshold": _env_float("TELEGRAM_FLOOD_SLEEP_THRESHOLD", FLOOD_SLEEP_THRESHOLD),
        "request_retries":       _env_int("TELEGRAM_REQUEST_RETRIES", REQUEST_RETRIES),
        "retry_delay":           _env_float("TELEGRAM_RETRY_DELAY", RETRY_DELAY),
        "timeout":               _env_float("TELEGRAM_REQUEST_TIMEOUT", REQUEST_TIMEOUT),
        "device_model":          _env_str("TELEGRAM_DEVICE_MODEL", DEVICE_MODEL),
    }


# ── Connection info builder ──────────────────────────────────────────────────

def _build_connection_kwargs(
    cfg: AccountConfig,
    conn: ConnectionSettings,
    session_override: str | None = None,
) -> dict:
    """
    Build the kwargs dict for TelegramClient constructor.

    Transport (v3.2.7): the system-wide ConnectionSettings decides
    direct / socks5 / cf via core/connection_selector.py's
    connection_mode_kwargs(). In "direct" mode (the default — and the
    fallback for every missing/inconsistent setting) the transport is
    exactly what 3.2.6 used, ConnectionTcpFull with no proxy kwarg.

    Session source (v3.2.15+): priority order:
    1. session_override (from rotation failover)
    2. cfg.session_string (from sessions.json via AccountConfig)
    3. cfg.session_path (file-based fallback)
    If a string session is used, connects via telethon.sessions.StringSession
    — no local .session file is touched. Otherwise, falls back to the
    file-based session at cfg.session_path exactly as before.

    Returns:
        Dict ready to be unpacked into TelegramClient(**kwargs).
    """
    # session_override (from rotation) takes priority, then cfg.session_string (from sessions.json)
    # sessions.json is the single source of truth for sessions (v3.2.15+)
    # If session_string is set in AccountConfig, it's a valid StringSession (no heuristics needed)
    session_source = session_override or cfg.session_string or ""
    if session_source:
        try:
            session = StringSession(session_source)
        except Exception as exc:
            # Invalid string session (corrupted sessions.json): fall back to the
            # file session — which, if it does not exist, is an EMPTY session
            # that will need a new login. Say so loudly.
            log.error(
                "[Account%d] Invalid string session (%s) — falling back to file session %s; "
                "a new login may be required", cfg.index, type(exc).__name__, cfg.session_path,
            )
            session = cfg.session_path
    else:
        session = cfg.session_path
    tuning = _tuning()
    kwargs = {
        "session":               session,
        "api_id":                cfg.api_id,
        "api_hash":              cfg.api_hash,
        # ConnectionTcpFull adds a sequence number and a CRC32 checksum to every
        # packet (ConnectionTcpAbridged sends only a length prefix), so a
        # corrupted packet on an unreliable link is detected rather than
        # silently mis-parsed. account_management/cli.py's short-lived
        # login/verify clients use Abridged — see the comment there.
        "flood_sleep_threshold": tuning["flood_sleep_threshold"],
        "request_retries":       tuning["request_retries"],
        "retry_delay":           tuning["retry_delay"],
        "timeout":               tuning["timeout"],
        "device_model":          tuning["device_model"],
        "system_version":        SYSTEM_VERSION,
        "app_version":           APP_VERSION,
        "catch_up":              CATCH_UP,
        "auto_reconnect":        False,  # Let our reconnector own reconnection
    }
    # v3.2.7: mode selection overrides the default ConnectionTcpFull
    # and may add a proxy kwarg (socks5). Direct mode reproduces the
    # pre-3.2.7 dict byte-for-byte.
    kwargs.update(connection_mode_kwargs(conn, default_connection=ConnectionTcpFull))
    return kwargs


# ── AccountClient wrapper ────────────────────────────────────────────────────

class AccountClient:
    """
    Per-account TelegramClient factory and lifecycle wrapper.

    Usage::

        >>> ac = AccountClient(cfg, conn)
        >>> client = ac.build()           # first build
        >>> # ... run the bot ...
        >>> client = ac.rebuild()         # after disconnect

    The wrapper keeps a reference to the current client so that other
    subsystems (reconnector, loader, watchers) can always access it
    via ``ac.client``.

    Phase 2 (F-04): All connection lifecycle goes through SessionConnectionManager.
    This wrapper delegates to the manager for connect/disconnect/reconnect.

    Attributes:
        cfg:    Immutable AccountConfig for this account.
        conn:   System-wide ConnectionSettings (v3.2.7) — never per-account.
        client: Current TelegramClient instance (None before first build).
    """

    def __init__(self, cfg: AccountConfig, conn: ConnectionSettings | None = None) -> None:
        self.cfg: AccountConfig = cfg
        # v3.2.7: None → direct (pre-3.2.7 behavior) so every existing
        # call site and test that constructs AccountClient(cfg) keeps
        # working unchanged; composition_root passes the real settings.
        self.conn: ConnectionSettings = conn or ConnectionSettings.direct_default()
        self.client: TelegramClient | None = None
        # Full SHA-256 fingerprint of the auth key the current client uses
        # (set after a successful connect; used to close the OLD key on failover).
        self.active_fingerprint: str | None = None
        # Session string of the last successful build. Survives failover so a later
        # reconnect never falls back to the pre-failover (dead) cfg.session_string.
        self._current_session_string: str | None = None
        # Session identity used by build(); allows build_async() to connect the
        # exact same object so handlers registered before connect remain attached.
        self._built_session_string: str | None = None
        # Pending session override set by SessionRotator after a failover; stays
        # pending until a build succeeds (see _commit_session).
        self._override_session_string: str | None = None
        # Connection manager for lifecycle (Phase 2)
        self._connection_manager = get_connection_manager()

    def _client_factory(self, session_override: str | None = None) -> TelegramClient:
        """Create a new TelegramClient instance with the configured session."""
        session_str = session_override or self._get_session_for_build()
        kwargs = _build_connection_kwargs(self.cfg, self.conn, session_str)
        return TelegramClient(**kwargs)

    def _is_string_session(self, session_str) -> bool:
        """True if *session_str* is a valid StringSession (not a file path)."""
        if not session_str or session_str == self.cfg.session_path:
            return False
        return _is_valid_string_session(session_str)

    async def _connect_file_session(self) -> TelegramClient:
        """Connect a legacy file-session client (no auth-key fingerprint available)."""
        client = self.client
        if client is None or client.is_connected():
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:
                    pass
            kwargs = _build_connection_kwargs(self.cfg, self.conn, None)
            client = TelegramClient(**kwargs)
        fingerprint = compute_auth_key_fingerprint(client.session)
        if fingerprint:
            # Existing SQLite/file sessions expose their auth key before connect.
            # Serialize only in memory so the same ownership registry used by
            # StringSession can reserve and supervise this exact Client object.
            session_string = StringSession.save(client.session)
            self.client = await self._connection_manager.connect_active(
                account_config=self.cfg,
                connection_settings=self.conn,
                session_string=session_string,
                client_factory=lambda: client,
            )
            self.active_fingerprint = fingerprint
            return self.client

        # An empty/new file session has no auth key to fingerprint yet. It is
        # not possible to register it under an authorization-key identity.
        try:
            await client.connect()
        except BaseException:
            try:
                await client.disconnect()
            except Exception:
                pass
            raise
        self.client = client
        self.active_fingerprint = None
        return client

    async def build_async(self) -> TelegramClient:
        """
        Build and connect a new TelegramClient for this account (async).

        Phase 2 (F-04): Delegates to SessionConnectionManager.connect_active()
        which enforces single-owner-per-auth-key invariant.

        Returns:
            The newly created and connected TelegramClient (also stored in self.client).
        """
        session_str = self._get_session_for_build()
        if session_str and session_str != self.cfg.session_path:
            source = "override (rotation)" if session_str != self.cfg.session_string else "string session"
        else:
            source = "file session"

        log.info(
            "[Account%d] Client building via ConnectionManager — %s (%s).",
            self.cfg.index,
            self.conn.describe(),
            source,
        )

        if not self._is_string_session(session_str):
            self.client = await self._connect_file_session()
            return self.client

        # Reuse the prebuilt client whenever it represents this same session.
        # AccountLoader installs event handlers on that object before connect.
        pending_client = self.client
        if (
            pending_client is None
            or self._built_session_string != session_str
            or pending_client.is_connected()
        ):
            pending_client = self._client_factory(session_str)

        self.client = await self._connection_manager.connect_active(
            account_config=self.cfg,
            connection_settings=self.conn,
            session_string=session_str,
            client_factory=lambda: pending_client,
        )
        self.active_fingerprint = compute_auth_key_fingerprint(self.client.session) or None
        self._commit_session()
        return self.client

    def build(self) -> TelegramClient:
        """
        Build a new TelegramClient (sync version for backward compatibility).

        NOTE: This does NOT connect. Use build_async() for full connection.
        For compatibility with existing callers that expect immediate connect,
        this builds the client but connection is deferred.
        """
        session_str = self._get_session_for_build()
        kwargs = _build_connection_kwargs(self.cfg, self.conn, session_str)
        self.client = TelegramClient(**kwargs)
        self._built_session_string = session_str
        if session_str and session_str != self.cfg.session_path:
            source = "override (rotation)" if session_str != self.cfg.session_string else "string session"
        else:
            source = "file session"
        log.info(
            "[Account%d] Client built (sync, not connected) — %s (%s).",
            self.cfg.index,
            self.conn.describe(),
            source,
        )
        return self.client

    async def rebuild_async(self) -> TelegramClient:
        """
        Rebuild and reconnect the client after a disconnect (async).

        Phase 2 (F-04): Delegates to SessionConnectionManager.reconnect_active()
        which performs controlled disconnect then connects new client.

        Returns:
            The newly created and connected TelegramClient (also stored in self.client).
        """
        session_str = self._get_session_for_build()
        log.info(
            "[Account%d] Client rebuilding via ConnectionManager — %s.",
            self.cfg.index,
            self.conn.describe(),
        )

        if not self._is_string_session(session_str):
            self.client = await self._connect_file_session()
            return self.client

        self.client = await self._connection_manager.reconnect_active(
            account_config=self.cfg,
            connection_settings=self.conn,
            session_string=session_str,
            client_factory=lambda: self._client_factory(session_str),
        )
        self.active_fingerprint = compute_auth_key_fingerprint(self.client.session) or None
        self._commit_session()
        return self.client

    def rebuild(self) -> TelegramClient:
        """
        Rebuild the client after a disconnect (sync version for backward compatibility).

        NOTE: This does NOT connect. The reconnector should call rebuild_async().
        This method simply clears the old reference and builds a fresh client.
        """
        # Clear old reference (reconnector already disconnected it via manager)
        self.client = None
        return self.build()

    # ── Session rotation support (v3.2.15+) ──────────────────────────────────

    def use_session_string(self, session_string: str) -> None:
        """
        Override the session string for the next build/rebuild.

        Called by SessionRotator after a successful failover. The override is
        NOT consumed by reading it: it stays pending until a build succeeds
        (see _commit_session), and from then on it becomes the session used by
        every later reconnect.
        """
        self._override_session_string = session_string
        log.info(
            "[Account%d] Session override set for next build (rotation).",
            self.cfg.index,
        )

    def _commit_session(self) -> None:
        """Call after a SUCCESSFUL connect: promote a pending override to 'current'."""
        if self._override_session_string is not None:
            self._current_session_string = self._override_session_string
            self._override_session_string = None

    def get_session_for_build(self) -> str:
        """Return the effective session source without consuming overrides."""
        return self._get_session_for_build()

    def create_client(self, session_override: str | None = None) -> TelegramClient:
        """Create a disconnected client through the configured transport factory."""
        return self._client_factory(session_override)

    def commit_session(self) -> None:
        """Commit a pending session override after a successful connection."""
        self._commit_session()

    def _get_session_for_build(self) -> str:
        """
        Get the session to use for building the client (pure read, no side effects).

        Priority:
        1. Pending override (failover not yet confirmed by a successful connect)
        2. Current session (last successful failover target)
        3. Config session_string (from sessions.json via AccountConfig)
        4. File session path (fallback)
        """
        if self._override_session_string is not None:
            return self._override_session_string
        if self._current_session_string:
            return self._current_session_string
        session_string = self.cfg.session_string
        if session_string:
            if _is_valid_string_session(session_string):
                return session_string
            log.error("[Account%d] Invalid session_string in config, falling back to file session — "
                      "a new login may be required", self.cfg.index)
            return self.cfg.session_path
        return self.cfg.session_path

    async def get_user_dc_id(self) -> int:
        """
        Get the DC id the current client is connected to (used by CF mode to
        probe the correct WebSocket endpoint).

        session.dc_id is authoritative and needs no network call, so it is used
        first (also when the client is momentarily disconnected). GetConfig IP
        matching is only a fallback. Returns 2 if nothing can be determined.
        """
        client = self.client
        if client is None:
            log.warning("[Account%d] Cannot get DC ID: no client", self.cfg.index)
            return 2

        dc_id = getattr(getattr(client, "session", None), "dc_id", None)
        if dc_id:
            return int(dc_id)

        if client.is_connected():
            try:
                from telethon.tl.functions.help import GetConfigRequest
                result = await client(GetConfigRequest())
                for dc_opt in getattr(result, "dc_options", None) or []:
                    if dc_opt.ip_address == client.session.server_address:
                        return dc_opt.id
            except Exception as exc:
                log.warning("[Account%d] Failed to get DC ID from GetConfigRequest: %s", self.cfg.index, exc)

        log.warning("[Account%d] Could not detect DC ID, using fallback DC 2", self.cfg.index)
        return 2


# ── Public API ───────────────────────────────────────────────────────────────

__all__ = [
    "AccountClient",
    # Tuning constants (exported for inspection/override)
    "FLOOD_SLEEP_THRESHOLD",
    "REQUEST_RETRIES",
    "RETRY_DELAY",
    "REQUEST_TIMEOUT",
    "DEVICE_MODEL",
    "SYSTEM_VERSION",
    "APP_VERSION",
]
