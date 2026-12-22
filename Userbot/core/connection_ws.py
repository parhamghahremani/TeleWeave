"""
Userbot/core/connection_ws.py  (new in v3.2.7, Phase 3)
════════════════════════════════════════════════════════════════
MTProto over WebSocket ("cf" connection mode).

Telegram's official web client reaches MTProto over a WebSocket
transport: the same "obfuscated2" framing as ConnectionTcpObfuscated
— a 64-byte obfuscation header followed by AES-CTR-encrypted
abridged packets — carried in binary WebSocket frames against

    wss://<dc-name>(-1).web.telegram.org/apiws

with the subprotocol header ``Sec-WebSocket-Protocol: binary``.

Why that helps on filtered networks: ``*.web.telegram.org`` sits on
Cloudflare's edge, so the TLS+WS handshake looks like ordinary HTTPS
to a Cloudflare front. When even that hostname is blocked (DNS
poisoned to raw Telegram IPs), the same transport works through the
owner's personal relay Worker (cloudflare/tg-relay-worker.js), which
forwards frames byte-for-byte:

    wss://<worker>.workers.dev/<dc-host>/apiws

Design — deliberately two small pieces on top of Telethon:

  • WsStream — a minimal RFC 6455 client (handshake + framing) that
    quacks like the asyncio reader/writer pair Telethon's Connection
    expects: readexactly() / write() / drain() / close() /
    wait_closed(). No third-party dependency, so cf mode works on a
    bare Python install (Termux included).

  • ConnectionWs* — subclasses of Telethon's ObfuscatedConnection
    that reuse its ObfuscatedIO (the obfuscated2 AES-CTR layer) and
    AbridgedPacketCodec verbatim, only swapping the raw TCP socket
    for WsStream. The crypto/frame layer is therefore Telethon's own
    battle-tested code; what is new here is transport only.

AES-CTR is a stream cipher, so WebSocket frame boundaries have no
meaning to MTProto — every write() becomes one binary frame, and
readexactly() just reassembles whatever the frames carry.

Public API (used by core/connection_selector.py):
    make_ws_connection_class(conn) → the Telethon connection class
        for the current settings: via the personal Worker when one
        is configured, directly to web.telegram.org otherwise.
    ws_probe_target(conn)      → (host, port) for the reconnector's
        cheap probes.

Logging: WsStream logs through Telethon's own connection logger
(``telethon.network.connection.connection``). Its DEBUG lines (keepalive,
pings) only appear when that logger is allowed to emit DEBUG — set the
environment variable TELETHON_NETWORK_LOG_LEVEL=DEBUG (see logging_setup).

Environment: WS_KEEPALIVE_INTERVAL (direct/socks5, default 15 s) and
WS_KEEPALIVE_INTERVAL_CF (cf mode, default 10 s); 0 disables, positive
values are clamped to at least 1 s.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import os
import ssl
import struct

from telethon.network.connection.connection import ObfuscatedConnection
from telethon.network.connection.tcpabridged import AbridgedPacketCodec
from telethon.network.connection.tcpobfuscated import ObfuscatedIO

from Userbot.config.models import ConnectionSettings
from Userbot.core.domain_normalizer import normalize_worker_domain
from Userbot.core.logging_setup import get_logger

log = get_logger(__name__)

# Telegram's official web endpoints: DC id → hostname prefix
# ("-1" raises the per-hostname simultaneous-connection limit and
# is what the official web client itself dials).
_DC_NAMES = {
    1: "pluto",
    2: "venus",
    3: "aurora",
    4: "vesta",
    5: "flora",
}
_WS_PORT = 443
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

#: Largest WebSocket frame accepted from the peer. MTProto messages are far
#: smaller; the cap stops a faulty or hostile server from forcing a huge
#: allocation with a single frame header.
_MAX_FRAME_BYTES = 16 * 1024 * 1024
#: RFC 6455 §5.5: control frames (ping/pong/close) carry at most 125 bytes.
_MAX_CONTROL_PAYLOAD = 125
#: Consume-offset compaction threshold of the receive buffer.
_COMPACT_BUFFER_AT = 64 * 1024

# Browser identity sent in the handshake (the edge expects a browser-like
# client). Bump when it gets stale.
_WS_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)

_unknown_dc_warned: set = set()


def dc_ws_host(dc_id: int) -> str:
    """Map a Telegram DC id to its official WebSocket endpoint host.

    An unknown DC id falls back to DC2's host — logged once, because an
    auth key belongs to ONE data center and would be rejected elsewhere.
    """
    name = _DC_NAMES.get(dc_id)
    if name is None:
        if dc_id not in _unknown_dc_warned:
            _unknown_dc_warned.add(dc_id)
            log.warning("Unknown Telegram DC id %r for the WebSocket endpoint — falling back to DC2", dc_id)
        name = "venus"
    return f"{name}-1.web.telegram.org"


def _worker_host(conn: ConnectionSettings) -> str:
    """The normalized Worker hostname, or "" when none is configured/usable."""
    raw = getattr(conn, "cf_worker_domain", "") or ""
    if not raw:
        return ""
    host = normalize_worker_domain(raw)
    if not host:
        log.warning("cf Worker domain %r is not a valid hostname — ignoring it (direct web.telegram.org route)", raw)
    return host


def ws_probe_target(conn: ConnectionSettings, dc_id: int = 2) -> tuple[str, int]:
    """
    What the reconnector's cheap probes should dial in cf mode: the
    host the client will actually connect to — the personal Worker
    when one is configured (its edge is what must be reachable),
    otherwise Telegram's own web endpoint for the user's DC.

    Args:
        conn: ConnectionSettings
        dc_id: The user's Telegram DC ID (1-5). Defaults to 2 if not available.
    """
    worker = _worker_host(conn)
    if worker:
        return (worker, _WS_PORT)
    return (dc_ws_host(dc_id), _WS_PORT)


def _xor_mask(data: bytes, key: bytes) -> bytes:
    """
    XOR `data` with the repeating 4-byte `key` (RFC 6455 masking),
    via a single wide-int XOR — fast even for MTProto-sized payloads
    (file uploads reach hundreds of KB per frame).
    """
    if not data:
        return data
    repeated = (key * ((len(data) + 3) // 4))[: len(data)]
    return (
        int.from_bytes(data, "little") ^ int.from_bytes(repeated, "little")
    ).to_bytes(len(data), "little")


# ─── Keepalive configuration ──────────────────────────────────────────────
# CF mode needs a shorter keepalive because of Cloudflare edge idle
# timeouts. Defaults: 15 s for direct/socks5, 10 s for CF mode.
def _get_keepalive_interval(is_cf: bool = False) -> float:
    """Ping interval from env. 0 disables; other values are clamped to >= 1 s."""
    default = 10.0 if is_cf else 15.0
    key = "WS_KEEPALIVE_INTERVAL_CF" if is_cf else "WS_KEEPALIVE_INTERVAL"
    try:
        val = float(os.environ.get(key, str(default)))
    except ValueError:
        return default
    if val != val or val < 0:  # NaN or negative
        return default
    if val == 0:
        return 0.0
    return max(1.0, val)


class WsStream:
    """
    Minimal RFC 6455 WebSocket client over asyncio TLS, presenting
    the reader/writer surface Telethon's Connection machinery uses:

        readexactly(n) → bytes      (async, buffered across frames)
        write(data)                (sync, buffers one binary frame)
        drain()                    (async — flushes the transport)
        close() / wait_closed()    (graceful WS close, best-effort)

    Control frames are handled transparently inside readexactly():
    pings are answered with pongs, pongs ignored, close frames are
    echoed and surface as asyncio.IncompleteReadError — the exact
    signal Telethon's recv loop maps to "server closed the
    connection", so reconnects behave like any TCP drop.

    Outgoing pings (keepalive) prevent idle timeouts on the Cloudflare
    edge / Telegram WebSocket endpoints; see _get_keepalive_interval().
    """

    def __init__(self, host: str, path: str, log=None, is_cf: bool = False):
        self._host = host
        self._path = path
        self._log = log
        self._tr_reader: asyncio.StreamReader | None = None
        self._tr_writer: asyncio.StreamWriter | None = None
        self._buf = bytearray()
        self._pos = 0  # consume offset into _buf (avoids a memmove per read)
        self._eof = False
        self._keepalive_task: asyncio.Task | None = None
        self._keepalive_interval = _get_keepalive_interval(is_cf=is_cf)

    # ── connect / handshake ─────────────────────────────────────

    async def connect(self, timeout=None, local_addr=None) -> None:
        """Open the TLS connection and perform the WebSocket upgrade.

        On ANY failure (refused upgrade, bad accept token, timeout,
        cancellation) the half-open socket is closed before the error
        propagates — the caller never receives the stream, so nobody else
        could close it (it used to leak one file descriptor per failed
        attempt).
        """
        try:
            await self._open_and_upgrade(timeout, local_addr)
        except BaseException:
            self._abort_transport()
            raise

    def _abort_transport(self) -> None:
        writer = self._tr_writer
        self._eof = True
        if writer is not None:
            try:
                writer.close()
            except Exception:
                pass

    async def _open_and_upgrade(self, timeout, local_addr) -> None:
        ctx = ssl.create_default_context()
        open_kw = {"ssl": ctx}
        if local_addr is not None:
            open_kw["local_addr"] = local_addr

        self._tr_reader, self._tr_writer = await asyncio.wait_for(
            asyncio.open_connection(self._host, _WS_PORT, **open_kw),
            timeout=timeout,
        )

        # The handshake the official web client sends; the Origin
        # header matches what telegram.org's edge expects from
        # browsers (verified against the live endpoint 2026-10-25).
        key = base64.b64encode(os.urandom(16)).decode()
        request = (
            f"GET {self._path} HTTP/1.1\r\n"
            f"Host: {self._host}\r\n"
            f"User-Agent: {_WS_USER_AGENT}\r\n"
            "Origin: https://web.telegram.org\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "Sec-WebSocket-Protocol: binary\r\n"
            "\r\n"
        )
        self._tr_writer.write(request.encode())
        await self._tr_writer.drain()

        try:
            head = await asyncio.wait_for(
                self._tr_reader.readuntil(b"\r\n\r\n"), timeout=timeout
            )
        except asyncio.IncompleteReadError as e:
            # Server answered something and hung up — surface the
            # partial HTTP head so the operator sees WHY (403/404/…).
            partial = e.partial.decode("utf-8", "replace")[:512]
            raise ConnectionError(
                f"{self._host} closed during WebSocket handshake: {partial}"
            ) from e
        except asyncio.LimitOverrunError as e:
            raise ConnectionError(
                f"{self._host} sent an oversized/invalid HTTP response head during WebSocket handshake"
            ) from e
        head_text = head.decode("utf-8", "replace")

        if " 101 " not in head_text.split("\r\n", 1)[0]:
            raise ConnectionError(
                f"{self._host} refused WebSocket upgrade: "
                + head_text.split("\r\n", 1)[0]
            )

        # Defense-in-depth: verify the accept token, which proves the
        # peer speaks real WebSocket (and is the endpoint we asked
        # for, not a transparent middlebox).
        want = base64.b64encode(
            hashlib.sha1((key + _WS_GUID).encode()).digest()
        ).decode()
        got = ""
        for line in head_text.split("\r\n"):
            if line.lower().startswith("sec-websocket-accept:"):
                got = line.split(":", 1)[1].strip()
                break
        if got != want:
            raise ConnectionError(
                f"{self._host} bad Sec-WebSocket-Accept (middlebox?)"
            )
        # NOTE: Telegram's edge does NOT echo Sec-WebSocket-Protocol —
        # per RFC 6455 that means "subprotocol declined", and the
        # binary channel works regardless (verified live), so a
        # missing echo is not an error.

        if self._keepalive_interval > 0:
            self._keepalive_task = asyncio.create_task(
                self._keepalive_loop(),
                name=f"ws_keepalive_{self._host}"
            )

    # ── writer surface (sync write + async drain, like StreamWriter) ──

    def _writer_closing(self) -> bool:
        w = self._tr_writer
        if w is None:
            return True
        is_closing = getattr(w, "is_closing", None)
        return bool(is_closing()) if callable(is_closing) else False

    def write(self, data: bytes) -> None:
        """Queue `data` as one masked binary frame. Sync by design —
        Telethon's send loop calls write() then awaits drain().

        Raises ConnectionError when the stream is not connected or already
        closed (a closed asyncio transport would silently drop the data)."""
        if not data:
            return
        if self._writer_closing():
            raise ConnectionError("WebSocket is not connected or already closed")
        mask = os.urandom(4)
        header = bytearray(b"\x82")  # FIN + binary opcode
        n = len(data)
        if n < 126:
            header.append(0x80 | n)
        elif n < (1 << 16):
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        header += mask
        self._tr_writer.write(bytes(header) + _xor_mask(data, mask))

    async def drain(self) -> None:
        if self._tr_writer is None:
            raise ConnectionError("WebSocket is not connected")
        await self._tr_writer.drain()

    # ── reader surface ──────────────────────────────────────────

    async def readexactly(self, n: int) -> bytes:
        while len(self._buf) - self._pos < n:
            if self._eof:
                partial = bytes(self._buf[self._pos:])
                self._buf.clear()
                self._pos = 0
                raise asyncio.IncompleteReadError(partial, n)
            await self._read_frame()
        end = self._pos + n
        out = bytes(self._buf[self._pos:end])
        self._pos = end
        if self._pos >= len(self._buf):
            self._buf.clear()
            self._pos = 0
        elif self._pos >= _COMPACT_BUFFER_AT:
            del self._buf[:self._pos]
            self._pos = 0
        return out

    async def _read_frame(self) -> None:
        """Read one WebSocket frame into the buffer. Data frames
        append their payload; control frames (ping/pong/close) are
        handled inline."""
        hdr = await self._tr_reader.readexactly(2)
        opcode = hdr[0] & 0x0F
        masked = bool(hdr[1] & 0x80)
        length = hdr[1] & 0x7F
        if length == 126:
            length = struct.unpack(
                ">H", await self._tr_reader.readexactly(2)
            )[0]
        elif length == 127:
            length = struct.unpack(
                ">Q", await self._tr_reader.readexactly(8)
            )[0]
        if length > _MAX_FRAME_BYTES:
            raise ConnectionError(f"WebSocket frame too large ({length} bytes)")
        if opcode >= 0x8 and length > _MAX_CONTROL_PAYLOAD:
            raise ConnectionError(f"WebSocket control frame too large ({length} bytes)")
        mask = await self._tr_reader.readexactly(4) if masked else None
        payload = await self._tr_reader.readexactly(length)
        if mask:
            payload = _xor_mask(payload, mask)

        if opcode in (0x1, 0x2, 0x0):  # text/binary/continuation
            self._buf += payload
            return
        if opcode == 0x9:  # ping → pong, echoing the payload
            try:
                m = os.urandom(4)
                self._tr_writer.write(
                    b"\x8a" + bytes([0x80 | len(payload)]) + m
                    + _xor_mask(payload, m)
                )
            except Exception:
                pass
            return
        if opcode == 0xA:  # unsolicited pong — ignore
            return
        if opcode == 0x8:  # close → echo, then EOF for our reader
            self._eof = True
            try:
                m = os.urandom(4)
                self._tr_writer.write(
                    b"\x88" + bytes([0x80 | len(payload)]) + m
                    + _xor_mask(payload, m)
                )
            except Exception:
                pass
            self._tr_writer.close()
            return
        # Unknown opcode: RFC 6455 says fail the connection.
        raise ConnectionError(f"unexpected WebSocket opcode {opcode}")

    # ── close surface ────────────────────────────────────────────

    def close(self) -> None:
        # Cancel keepalive first
        if self._keepalive_task is not None and not self._keepalive_task.done():
            self._keepalive_task.cancel()
        self._keepalive_task = None
        self._eof = True  # later reads end cleanly with IncompleteReadError

        if self._tr_writer is None or self._tr_writer.is_closing():
            return
        try:  # best-effort clean close frame (masked, empty payload)
            self._tr_writer.write(b"\x88\x80" + os.urandom(4))
        except Exception:
            pass
        self._tr_writer.close()

    async def wait_closed(self) -> None:
        """Wait for the transport to close; a broken TLS shutdown is not an error."""
        if self._tr_writer is None:
            return
        try:
            await self._tr_writer.wait_closed()
        except (OSError, ssl.SSLError) as exc:
            if self._log:
                self._log.debug("WebSocket wait_closed: %s", exc)

    # ── Keepalive / ping loop ─────────────────────────────────────────────

    async def _keepalive_loop(self) -> None:
        """
        Send periodic WebSocket ping frames to keep the connection alive
        through Cloudflare edge / Telegram WebSocket idle timeouts.

        The ping is only WRITTEN (no drain()): it is 6 bytes, and draining
        here would contend with Telethon's own send loop on the same
        StreamWriter flow-control state.
        """
        if self._log:
            self._log.debug("WebSocket keepalive started for %s (interval=%.1fs)", self._host, self._keepalive_interval)
        try:
            while not self._eof and not self._writer_closing():
                await asyncio.sleep(self._keepalive_interval)
                if self._eof or self._writer_closing():
                    break
                try:
                    # Ping frame (opcode 0x9), empty payload, masked
                    self._tr_writer.write(b"\x89\x80" + os.urandom(4))
                    if self._log:
                        self._log.debug("WebSocket ping sent to %s", self._host)
                except Exception as exc:
                    if self._log:
                        self._log.debug("WebSocket ping failed: %s", exc)
                    # Connection likely dead; readexactly will surface the error
                    break
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            if self._log:
                self._log.warning("Keepalive loop error: %s", exc)
            # A keepalive failure must not crash the connection
        finally:
            if self._log:
                self._log.debug("WebSocket keepalive stopped for %s", self._host)


class _ConnectionWsBase(ObfuscatedConnection):
    """
    Common WebSocket transport: same obfuscated2 + abridged stack as
    ConnectionTcpObfuscated, over WsStream. Subclasses provide the
    endpoint via ws_endpoint().
    """

    packet_codec = AbridgedPacketCodec
    obfuscated_io = ObfuscatedIO  # Telethon's own obfuscated2 layer

    def ws_endpoint(self) -> tuple[str, str]:
        """→ (tls_host, path) the WsStream should dial."""
        raise NotImplementedError

    # NOTE: the parameter must stay named ``ssl`` — Telethon calls
    # ``self._connect(timeout=timeout, ssl=ssl)`` with keywords.
    async def _connect(self, timeout=None, ssl=None):
        # "cf" is its own TLS route; the `ssl` argument Telethon
        # passes is None for TCP transports (MTProto does its own
        # crypto) and is deliberately ignored — the wss channel
        # always encrypts.
        host, path = self.ws_endpoint()
        ws = WsStream(host, path, log=self._log, is_cf=True)
        await ws.connect(timeout=timeout, local_addr=self._local_addr)
        self._reader = ws  # one object serves both roles: it has
        self._writer = ws  # readexactly/write/drain/close/wait_closed
        try:
            self._codec = self.packet_codec(self)
            self._init_conn()  # writes the 64-byte obfuscation header
            await self._writer.drain()
        except BaseException:
            ws.close()
            raise

    def __str__(self):
        host, path = self.ws_endpoint()
        return f"wss://{host}{path}"


class ConnectionWsDirect(_ConnectionWsBase):
    """cf mode, zero-configuration route: straight to Telegram's own
    *.web.telegram.org endpoints (works whenever the ISP blocks raw
    Telegram IPs but not Cloudflare-fronted hostnames)."""

    def ws_endpoint(self) -> tuple[str, str]:
        return (dc_ws_host(self._dc_id), "/apiws")


class ConnectionWsViaWorker(_ConnectionWsBase):
    """cf mode behind the owner's personal relay Worker
    (cloudflare/tg-relay-worker.js): survives ISPs that also block
    *.web.telegram.org DNS. WORKER_DOMAIN is set per-class by
    make_ws_connection_class() below."""

    WORKER_DOMAIN = ""

    def ws_endpoint(self) -> tuple[str, str]:
        return (self.WORKER_DOMAIN, f"/{dc_ws_host(self._dc_id)}/apiws")


@functools.lru_cache(maxsize=16)
def _worker_connection_class(domain: str) -> type:
    """One connection subclass per Worker domain (cached: the selector asks for
    one on every client build and rebuild; classes would otherwise pile up)."""
    return type(
        "ConnectionWsViaWorker",
        (ConnectionWsViaWorker,),
        {"WORKER_DOMAIN": domain},
    )


def make_ws_connection_class(conn: ConnectionSettings) -> type:
    """
    The Telethon connection class for the current system-wide cf
    settings: via the personal Worker when a (valid) domain is configured,
    directly to Telegram's endpoints otherwise.

    The subclass carries the worker domain as a class attribute (Telethon
    instantiates connection classes itself with (ip, port, dc_id, loggers,
    proxy, local_addr) — there is no kwarg channel for extra settings).
    The domain is normalized here (idempotent) so a value that bypassed the
    config loader/settings menu cannot be dialed raw.
    """
    worker = _worker_host(conn)
    if worker:
        return _worker_connection_class(worker)
    return ConnectionWsDirect
