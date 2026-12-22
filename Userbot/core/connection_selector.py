"""
Userbot/core/connection_selector.py
════════════════════════════════════════════════════════════════
Connection-mode selection — the single place that turns a
ConnectionSettings instance into Telethon constructor arguments.

Modes:
  • "direct" — ConnectionTcpFull / ConnectionTcpAbridged, no proxy.
      This is the default and the fallback whenever anything is missing
      or inconsistent (e.g. socks5 selected but no host configured).
  • "socks5" — same TCP transports, Telethon's native `proxy=` tuple
      routed through a SOCKS5 server (python-socks preferred, PySocks
      fallback — Telethon picks automatically).
  • "cf"     — MTProto over WebSocket via Telegram's own
      *.web.telegram.org endpoints (behind Cloudflare), or via a
      personal Cloudflare Worker when one is configured.

Every client this process ever builds — the long-lived per-account
clients (core/telegram_client.py) AND the short-lived login/verify
clients (account_management/cli.py, core/session_rotator.py) — asks THIS
module which transport to use. There is deliberately no per-account
connection config: one system-wide mode for everything, per the
ConnectionSettings docstring in config/models.py.

The cf-specific connection classes live in core/connection_ws.py.
The Worker domain is normalized exactly once, where it enters the system
(config loader / settings menu, via core/domain_normalizer.py); the
helpers in connection_ws.py re-normalize defensively because that is
idempotent and cheap.

Public API:
    connection_mode_kwargs(conn, default_connection) → dict fragment
        ("connection" and optionally "proxy" kwargs)
    probe_host_port(conn, dc_id, direct_host) → (host, port)
        what the reconnector's cheap probes should test in this mode
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import importlib.util

from telethon.network.connection import ConnectionTcpFull

from Userbot.config.models import ConnectionSettings
from Userbot.core.connection_ws import (
    make_ws_connection_class,
    ws_probe_target,
)
from Userbot.core.logging_setup import get_logger

log = get_logger(__name__)

#: Telegram DC2 — the endpoint the cheap "can we reach Telegram" probes dial
#: in direct mode (unchanged since before the connection modes existed).
_DEFAULT_DIRECT_PROBE: tuple[str, int] = ("149.154.167.50", 443)

_socks_lib_warned = False


def _warn_if_no_socks_library() -> None:
    """Log (once) a clear hint when neither python-socks nor PySocks is installed.

    Without either, Telethon fails later, mid-connect, with an obscure
    ImportError; the hint makes the cause obvious in the log.
    """
    global _socks_lib_warned
    if _socks_lib_warned:
        return
    if importlib.util.find_spec("python_socks") is None and importlib.util.find_spec("socks") is None:
        _socks_lib_warned = True
        log.warning(
            "SOCKS5 mode is selected but neither 'python-socks' nor 'PySocks' is "
            "installed — connections will fail. Install one: pip install python-socks[asyncio]"
        )


def connection_mode_kwargs(
    conn: ConnectionSettings,
    default_connection: type | None = None,
) -> dict:
    """
    Build the Telethon constructor kwargs for the given connection mode.

    Args:
        conn: The system-wide ConnectionSettings (never per-account).
        default_connection: The transport class the caller would have
            used in direct mode (core/telegram_client.py passes
            ConnectionTcpFull; account_management/cli.py passes
            ConnectionTcpAbridged). Only actually used in "direct"
            and "socks5" modes — "cf" has its own WebSocket transport.

    Returns:
        A dict with at least a "connection" key; "socks5" mode adds a
        "proxy" key. Unpack with TelegramClient(**{**base, **frag}).
    """
    if conn.is_socks5():
        _warn_if_no_socks_library()
        # Telethon's positional proxy-tuple format, as unpacked by
        # Connection._proxy_connect() → _parse_proxy():
        # (proxy_type, addr, port, rdns, username, password).
        # rdns=True resolves the target hostname through the proxy, which
        # is what we want for Telegram's DC hostnames.
        proxy = (
            "socks5",
            conn.socks_host,
            conn.socks_port,
            True,
            conn.socks_user or None,
            conn.socks_pass or None,
        )
        return {
            "connection": default_connection or ConnectionTcpFull,
            "proxy": proxy,
        }

    if conn.is_cf():
        # MTProto over WebSocket — via the personal Cloudflare Worker when
        # one is configured, directly to Telegram's own *.web.telegram.org
        # endpoints otherwise. `default_connection` is ignored on purpose:
        # cf has its own transport (obfuscated2-over-WS reuses Telethon's
        # stack, but the socket layer is WsStream, not a TCP transport).
        return {"connection": make_ws_connection_class(conn)}

    # "direct" — whether by choice or by fallback (socks5 selected but
    # host empty → is_socks5() is False → treated as direct).
    return {"connection": default_connection or ConnectionTcpFull}


def probe_host_port(
    conn: ConnectionSettings | None,
    dc_id: int = 2,
    direct_host: str | None = None,
) -> tuple[str, int]:
    """
    The (host, port) the reconnector's cheap connectivity probes should
    test for THIS connection mode. The probe answers "is the *route this
    client actually uses* reachable?", so it must dial what the client dials:

    "direct": Telegram's DC. *direct_host* (normally the current client's
        ``session.server_address``) is used when known, else DC2's IP.

    "socks5": the SOCKS5 proxy itself. Telegram's IP is deliberately NOT
        probed: socks5 is chosen precisely where the direct route is
        blocked, so a direct probe would report "Telegram down" while the
        proxy works fine and send the reconnector into long backoffs.
        (Whether the proxy can reach Telegram is Telethon's connect result.)

    "cf": the WebSocket endpoint the client will actually dial — the
        personal Worker's edge when one is configured, Telegram's own web
        endpoint otherwise (ws_probe_target in connection_ws.py).

    ``conn is None`` keeps the original behaviour for callers (and tests)
    that pass no mode at all: probe DC2.
    """
    if conn is None:
        return (direct_host or _DEFAULT_DIRECT_PROBE[0], _DEFAULT_DIRECT_PROBE[1])

    if conn.is_cf():
        return ws_probe_target(conn, dc_id)

    if conn.is_socks5():
        return (conn.socks_host, int(conn.socks_port))

    return (direct_host or _DEFAULT_DIRECT_PROBE[0], _DEFAULT_DIRECT_PROBE[1])


__all__ = ["connection_mode_kwargs", "probe_host_port"]
