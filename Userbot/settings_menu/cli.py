#!/usr/bin/env python3
"""
Userbot/settings_menu/cli.py
════════════════════════════════════════════════════════════════
Connection-settings manager (the repo-root settings.py shim calls main()).

Everything it writes goes to ONE file, `data/connection.json`, and applies
to the WHOLE system — the running bot (every account) and the account
manager alike. The file is read once at startup by
config/loader.load_connection_settings(), so a change takes effect the next
time the bot (or add_account.py) starts.

Modes (config/models.ConnectionSettings):
  • direct — the default, and the fallback whenever anything is missing.
  • socks5 — Telethon's native proxy tuple through a SOCKS5 server.
  • cf     — MTProto over WebSocket via Cloudflare:
      - without a Worker → Telegram's official `*.web.telegram.org` endpoints
      - with a Worker    → your relay Worker (cloudflare/tg-relay-worker.js)

Usage:
    python settings.py                          interactive menu (single keypress)
    python settings.py show                     print current settings
    python settings.py set-direct               mode = direct
    python settings.py set-socks5 [host port [user] [pass]]
    python settings.py set-cf-no-worker         cf, no worker domain
    python settings.py set-cf-worker [domain]   cf, with worker domain
    python settings.py test                     live test of the active route

Exit codes: 0 ok · 1 failed (save error, test failed, cancelled, no input) ·
2 bad arguments · 130 interrupted. Set NO_COLOR=1 to disable colors (they are
also off whenever stdout is not a terminal) and TELEWEAVE_DEBUG=1 to get full
tracebacks. All user-facing text is English (the console stays pure LTR).

Self-contained by design: no imports from account_management/ so this tool
stays launchable alone on Termux.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
import sys
from pathlib import Path

from Userbot import __version__
from Userbot.config.loader import (
    CONNECTION_FILE,
    load_connection_settings,
    save_connection_settings,
)
from Userbot.config.models import ConnectionSettings, Paths
from Userbot.core.domain_normalizer import clean_worker_domain

# ── Paths ─────────────────────────────────────────────────────────────────────
# settings_menu/cli.py → settings_menu/ → Userbot/ (the package root, which
# doubles as the data-dir parent exactly as in account_management/cli.py).
BASE_DIR = Path(__file__).resolve().parent.parent

_MAX_RETRIES = 5
_PROBE_TIMEOUT = 5.0


# ── Terminal colors ───────────────────────────────────────────────────────────
class C:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    CYAN = "\033[96m"
    WHITE = "\033[97m"


_COLOR_NAMES = ("RESET", "BOLD", "DIM", "GREEN", "YELLOW", "RED", "CYAN", "WHITE")


def _color_enabled() -> bool:
    """Colors only on a real terminal, and never when NO_COLOR is set."""
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _disable_colors() -> None:
    for name in _COLOR_NAMES:
        setattr(C, name, "")


def _enable_windows_ansi() -> None:
    """Enable ANSI output on Windows 10+ without launching a shell process."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass  # colors are cosmetic


def _ok(msg: str) -> None:
    print(f"{C.GREEN}  ✔  {msg}{C.RESET}")


def _err(msg: str) -> None:
    print(f"{C.RED}  ✘  {msg}{C.RESET}")


def _info(msg: str) -> None:
    print(f"{C.CYAN}  ›  {msg}{C.RESET}")


def _warn(msg: str) -> None:
    print(f"{C.YELLOW}  ⚠  {msg}{C.RESET}")


def _sep(char: str = "─", width: int = 70) -> None:
    print(f"{C.DIM}{char * width}{C.RESET}")


def _ask(prompt: str, default: str = "", secret: bool = False, allow_clear: bool = False) -> str:
    """
    Prompt for a value; empty input keeps *default*.

    secret       – input is not echoed, and the saved value is never shown.
    allow_clear  – typing a single '-' returns "" (clears the saved value).
    """
    suffix = ""
    if default:
        suffix = f" [{'saved' if secret else default}]"
        if allow_clear:
            suffix += " (Enter = keep, - = clear)"
    display = f"{C.BOLD}  {prompt}{suffix}: {C.RESET}"
    try:
        if secret:
            import getpass
            val = getpass.getpass(display)
        else:
            val = input(display).strip()
    except (KeyboardInterrupt, EOFError):
        print()
        raise
    if allow_clear and val == "-":
        return ""
    return val or default


# ── Mode labels ──────────────────────────────────────────────────────────────

#: ConnectionSettings.mode → human label shown in every menu.
_MODE_LABELS: dict[str, str] = {
    "direct": "Direct connection",
    "socks5": "SOCKS5 proxy",
    "cf": "Cloudflare (CF Proxy)",
}


def _describe(conn: ConnectionSettings) -> str:
    """One English line describing the ACTIVE route (mode + target)."""
    if conn.is_cf():
        target = conn.cf_worker_domain or "Telegram official endpoints (web.telegram.org)"
        return f"CF Proxy via {target}"
    if conn.is_socks5():
        return f"SOCKS5 proxy {conn.socks_host}:{conn.socks_port}"
    return "Direct connection (no proxy)"


def _connection_file_problem(paths: Paths) -> str | None:
    """Why data/connection.json is unusable, or None when it is absent or fine."""
    file = paths.data / CONNECTION_FILE
    if not file.exists():
        return None
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "cannot be read or is not valid JSON"
    if not isinstance(raw, dict):
        return "does not contain a JSON object"
    if "mode" in raw and raw["mode"] not in _MODE_LABELS:
        return f"has an unknown mode ({raw['mode']!r})"
    return None


def _warn_if_broken(paths: Paths) -> None:
    problem = _connection_file_problem(paths)
    if problem:
        _warn(f"data/{CONNECTION_FILE} {problem} — showing defaults (Direct). "
              "Saving a setting will overwrite the file.")


# ── Actions ──────────────────────────────────────────────────────────────────

def _print_header(title: str) -> None:
    _sep("═")
    print(f"{C.BOLD}{C.CYAN}  {title}{C.RESET}")
    _sep("═")


def _show_current(conn: ConnectionSettings) -> None:
    _print_header("Current Connection Settings")
    print()
    print(f"  Mode    : {C.BOLD}{_MODE_LABELS.get(conn.mode, conn.mode)}{C.RESET}")
    print(f"  Active  : {_describe(conn)}")
    if conn.is_socks5():
        print(f"  Username: {conn.socks_user or '—'}")
    if conn.is_cf():
        print(f"  Worker  : {conn.cf_worker_domain or '—'}")
    print(f"  {C.DIM}Stored in data/{CONNECTION_FILE} — applies system-wide"
          f" (bot AND account manager).{C.RESET}")
    print()


def _switch_mode(
    conn: ConnectionSettings,
    mode: str,
    cf_worker_domain: str | None = None,
) -> ConnectionSettings:
    """
    New settings with only the mode (and, for cf, the worker domain)
    changed — everything else (SOCKS5 details etc.) is carried over so
    switching back and forth never loses what the user typed before.
    """
    return ConnectionSettings(
        mode=mode,
        socks_host=conn.socks_host,
        socks_port=conn.socks_port,
        socks_user=conn.socks_user,
        socks_pass=conn.socks_pass,
        # None = keep the current domain; "" = explicitly no worker.
        cf_worker_domain=(
            conn.cf_worker_domain if cf_worker_domain is None else cf_worker_domain
        ),
    )


# SOCKS5 server address: a bare hostname / IPv4 / IPv6 — no scheme, no path, no spaces.
_SOCKS_HOST_RE = re.compile(r"^(?:[A-Za-z0-9._\-]+|[0-9A-Fa-f:.]+)$")


def _clean_socks_host(raw: str) -> str | None:
    """Validated bare host (brackets around IPv6 removed), or None."""
    host = raw.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host or len(host) > 253 or not _SOCKS_HOST_RE.match(host):
        return None
    return host


_BAD_HOST_MSG = "Not a valid address — use a bare IP or hostname (no socks5://, no path, no spaces)."


def _prompt_host(conn: ConnectionSettings, preset: str | None) -> str | None:
    if preset is not None:
        host = _clean_socks_host(preset)
        if host is None:
            _err(f"Invalid server address '{preset}'. {_BAD_HOST_MSG}")
        return host
    for attempt in range(1, _MAX_RETRIES + 1):
        raw = _ask("Server address (IP or domain)", default=conn.socks_host)
        host = _clean_socks_host(raw) if raw else None
        if host:
            return host
        _err(f"{_BAD_HOST_MSG} (Attempt {attempt}/{_MAX_RETRIES})")
    _err("Too many invalid attempts — nothing changed.")
    return None


def _prompt_port(conn: ConnectionSettings, preset: int | None) -> int | None:
    if preset is not None:
        return preset
    for attempt in range(1, _MAX_RETRIES + 1):
        raw = _ask("Port", default=str(conn.socks_port))
        try:
            candidate = int(raw)
        except ValueError:
            candidate = 0
        if 1 <= candidate <= 65535:
            return candidate
        _err(f"Port must be an integer between 1 and 65535. (Attempt {attempt}/{_MAX_RETRIES})")
    _err("Too many invalid attempts — nothing changed.")
    return None


def _edit_socks5(
    conn: ConnectionSettings,
    host: str | None = None,
    port: int | None = None,
    user: str | None = None,
    password: str | None = None,
) -> ConnectionSettings | None:
    """
    Edit the SOCKS5 server details. Any of host/port/user/password passed in
    (from the command line) is used as-is and not asked for again.
    Returns the new settings, or None when nothing should be saved.
    """
    _print_header("SOCKS5 Proxy Settings")
    print()
    print(f"  {C.DIM}Enter keeps the saved value; for username/password, - clears it.{C.RESET}")
    print()

    host = _prompt_host(conn, host)
    if host is None:
        return None
    port = _prompt_port(conn, port)
    if port is None:
        return None

    if user is None or password is None:
        print(f"  {C.DIM}If your server has no username/password, leave both empty.{C.RESET}")
    if user is None:
        user = _ask("Username (optional)", default=conn.socks_user, allow_clear=True)
    if password is None:
        password = _ask("Password (optional)", default=conn.socks_pass, secret=True, allow_clear=True)

    # A password needs a username. Ask only for the username again — the
    # address and port the user already typed are kept.
    attempt = 0
    while password and not user:
        attempt += 1
        if attempt > _MAX_RETRIES:
            _err("Too many invalid attempts — nothing changed.")
            return None
        _err("A password requires a username. Enter one (or clear the password in the next run).")
        user = _ask("Username", allow_clear=False)

    return ConnectionSettings(
        # A host was just given, so socks5 is clearly the intent — set the
        # mode too, exactly as if the user had picked it from the mode menu.
        mode="socks5",
        socks_host=host,
        socks_port=port,
        socks_user=user,
        socks_pass=password,
        cf_worker_domain=conn.cf_worker_domain,
    )


def _edit_cf_worker_domain(conn: ConnectionSettings) -> ConnectionSettings | None:
    """
    Ask for the personal relay Worker's hostname. When a domain is already
    saved it is offered as the default (Enter keeps it); with none saved,
    Enter cancels. Typing 'q' always cancels. Clearing the domain is what
    the separate "without Worker" option is for.
    """
    _print_header("Cloudflare — With Worker")
    print()
    print(f"  {C.DIM}The Worker relays the bot's WebSocket traffic to Telegram.{C.RESET}")
    print(f"  {C.DIM}Deploy cloudflare/tg-relay-worker.js first (see README),{C.RESET}")
    print(f"  {C.DIM}then enter the Worker's hostname below.{C.RESET}")
    print()
    if conn.cf_worker_domain:
        print(f"  {C.DIM}Enter keeps the saved domain; type q to cancel.{C.RESET}")
    else:
        print(f"  {C.DIM}Empty input (or q) cancels — nothing changes.{C.RESET}")
    print(f"  {C.DIM}To use Telegram's official endpoints instead, pick{C.RESET}")
    print(f"  {C.DIM}'without Worker' in the menu.{C.RESET}")
    print()

    current_domain = conn.cf_worker_domain or ""

    for attempt in range(1, _MAX_RETRIES + 1):
        raw = _ask("Worker domain (e.g. userbot-relay.your-name.workers.dev)", default=current_domain)
        if not raw or raw.lower() == "q":
            _info("Cancelled — nothing changed.")
            return None
        domain = clean_worker_domain(raw)
        if domain:
            return _switch_mode(conn, "cf", cf_worker_domain=domain)
        _err(f"Not a bare hostname (no http://, no path, no www). (Attempt {attempt}/{_MAX_RETRIES})")

    _err("Too many invalid attempts — nothing changed.")
    return None


# ── Connection tests ─────────────────────────────────────────────────────────

_NOTE_TCP = ("Note: This is a RAW TCP connectivity test. The bot uses Telethon with MTProto, "
             "retry, and keepalive — it may work even if this basic test fails.")
_NOTE_WS = ("Note: This is a RAW WebSocket handshake test without MTProto. The bot uses Telethon "
            "with retry/keepalive and may still work even if this test fails.")


async def _tcp_probe(host: str, port: int) -> Exception | None:
    """Open and close a plain TCP connection; the failure, or None on success."""
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=_PROBE_TIMEOUT
        )
    except (TimeoutError, OSError) as exc:
        return exc
    with contextlib.suppress(Exception):
        writer.close()
        await writer.wait_closed()
    return None


async def _test_connection_ws(conn: ConnectionSettings, host: str) -> bool:
    """
    CF-mode test: a real TLS + WebSocket Upgrade handshake against the
    exact (host, path) the live transport would dial, then a clean
    close — no MTProto bytes, no Telegram auth, so it is safe to repeat.

    The path comes from the transport's own ws_endpoint() logic via a
    throwaway instance of the connection class make_ws_connection_class()
    builds, pinned to DC 2 — the same probe DC core/connection_ws.py's
    ws_probe_target() uses — so this test cannot drift from the real route.
    """
    from Userbot.core.connection_ws import WsStream, make_ws_connection_class

    kls = make_ws_connection_class(conn)
    probe = kls.__new__(kls)  # no Telethon machinery — only ws_endpoint()
    probe._dc_id = 2
    _host, path = probe.ws_endpoint()
    print(f"  Test path    : {path}")
    print()

    ws = WsStream(host, path)
    try:
        await asyncio.wait_for(ws.connect(timeout=_PROBE_TIMEOUT), timeout=_PROBE_TIMEOUT)
    except (TimeoutError, OSError, ConnectionError, asyncio.LimitOverrunError) as exc:
        # Never leak the transport when the handshake died after TCP+TLS succeeded.
        with contextlib.suppress(Exception):
            ws.close()
        _err(f"WebSocket handshake failed ({type(exc).__name__}).")
        # WsStream embeds the server's status line / partial HTTP head in its
        # errors, so the operator sees WHY the upgrade failed.
        _warn(str(exc)[:200])
        _warn("If your network is filtered, set a Worker domain in CF mode, or use SOCKS5.")
        _info(_NOTE_WS)
        print()
        return False

    with contextlib.suppress(Exception):
        ws.close()
        await asyncio.wait_for(ws.wait_closed(), timeout=_PROBE_TIMEOUT)
    _ok("TLS + WebSocket handshake succeeded (HTTP 101) on the exact route the bot uses.")
    _info(_NOTE_WS)
    print()
    return True


async def _test_socks5(conn: ConnectionSettings, host: str, port: int) -> bool:
    """
    SOCKS5 test over the REAL route: reach the proxy server, then ask it
    (with the saved credentials) to open a connection to Telegram's DC —
    so a wrong address, a dead proxy and bad credentials are told apart.
    """
    print(f"  Proxy server : {conn.socks_host}:{conn.socks_port}")
    print()

    exc = await _tcp_probe(conn.socks_host, conn.socks_port)
    if exc is not None:
        _err(f"Could not reach the SOCKS5 server ({type(exc).__name__}).")
        _warn("Check the address and port, and that the proxy is running.")
        print()
        return False
    _ok("SOCKS5 server is reachable.")

    try:
        from python_socks import ProxyType
        from python_socks.async_.asyncio import Proxy
    except ImportError:
        _warn("python-socks is not installed — the proxy handshake was NOT tested.")
        _info(_NOTE_TCP)
        print()
        return True

    proxy = Proxy.create(
        proxy_type=ProxyType.SOCKS5,
        host=conn.socks_host,
        port=conn.socks_port,
        username=conn.socks_user or None,
        password=conn.socks_pass or None,
    )
    try:
        sock = await asyncio.wait_for(
            proxy.connect(dest_host=host, dest_port=port, timeout=_PROBE_TIMEOUT),
            timeout=_PROBE_TIMEOUT + 2,
        )
    except Exception as err:  # library errors vary by version; all mean "route failed"
        _err(f"The proxy did not connect us to Telegram ({type(err).__name__}).")
        detail = str(err)[:200]
        if detail:
            _warn(detail)
        if conn.socks_user:
            _warn("Check the username and password, and that the proxy allows connections to Telegram.")
        else:
            _warn("The proxy may require a username/password, or may block connections to Telegram.")
        print()
        return False
    with contextlib.suppress(Exception):
        sock.close()
    _ok(f"SOCKS5 handshake succeeded — {host}:{port} is reachable through the proxy.")
    _info("Note: This tests the proxy path without MTProto; the bot adds retry and keepalive on top.")
    print()
    return True


async def _test_connection(conn: ConnectionSettings) -> bool:
    """
    Cheap live test against the exact route this mode would use (never a
    Telegram API call, so it is safe to repeat). Returns True when the route
    works.

    direct: raw TCP connect · SOCKS5: proxy server + handshake through it ·
    CF: see _test_connection_ws().
    """
    from Userbot.core.connection_selector import probe_host_port

    _print_header("Connection Test")
    print()
    host, port = probe_host_port(conn)
    print(f"  Active route : {_describe(conn)}")
    via = " (through the proxy)" if conn.is_socks5() else ""
    print(f"  Test target  : {host}:{port}{via}")
    print()

    if conn.is_cf():
        return await _test_connection_ws(conn, host)
    if conn.is_socks5():
        return await _test_socks5(conn, host, port)

    exc = await _tcp_probe(host, port)
    if exc is not None:
        _err(f"Could not reach the target ({type(exc).__name__}).")
        _warn("If your network is filtered, choose SOCKS5 or CF mode from the menu.")
        print()
        return False
    _ok("Target is reachable.")
    _info(_NOTE_TCP)
    print()
    return True


def _restrict_permissions(path: Path) -> None:
    """Best effort: the file can hold a SOCKS5 password, so owner-only on POSIX."""
    if sys.platform == "win32":
        return
    with contextlib.suppress(OSError):
        path.chmod(0o600)


def _save(paths: Paths, conn: ConnectionSettings) -> bool:
    """Atomically persist *conn*; True on success."""
    old_umask = os.umask(0o077) if sys.platform != "win32" else None
    try:
        exc = save_connection_settings(paths, conn)
    finally:
        if old_umask is not None:
            os.umask(old_umask)
    if exc is not None:
        _err(f"Saving settings failed: {exc}")
        return False
    _restrict_permissions(paths.data / CONNECTION_FILE)
    _ok(f"Saved — new mode: {_describe(conn)}")
    _info("Takes effect the next time the bot (or add_account.py) starts.")
    return True


# ── Single-keypress input ────────────────────────────────────────────────────

def _read_key() -> str | None:
    """
    ONE keypress, no Enter needed.

    Returns the character; "" for a key to ignore (arrows, function keys,
    anything non-ASCII — the bytes it sent are swallowed so they cannot leak
    into the next prompt); None when a raw keypress is impossible (no TTY, or
    the platform library is missing) so the caller falls back to line input.

    Ctrl+C / Ctrl+D become KeyboardInterrupt / EOFError: in raw mode the
    terminal no longer turns them into signals.
    """
    if not sys.stdin.isatty():
        return None
    if sys.platform == "win32":
        try:
            import msvcrt
        except ImportError:
            return None
        try:
            ch = msvcrt.getwch()
            if ch in ("\x00", "\xe0"):
                msvcrt.getwch()  # arrow/function key: swallow the 2nd half
                return ""
        except (OSError, ValueError):
            return None
    else:
        try:
            import select
            import termios
            import tty
        except ImportError:
            return None
        try:
            fd = sys.stdin.fileno()
            old = termios.tcgetattr(fd)
            try:
                tty.setraw(fd)
                data = os.read(fd, 1)
                if data == b"\x1b" or (data and data[0] >= 0x80):
                    # Escape sequence / multi-byte character: drain what the
                    # terminal already sent and ignore the key.
                    while select.select([fd], [], [], 0.02)[0]:
                        os.read(fd, 32)
                    data = b"\x00"
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, old)
        except (termios.error, ValueError, OSError):
            return None
        if not data:
            raise EOFError
        ch = data.decode("latin-1")
        if ch == "\x00":
            return ""
    if ch == "\x03":  # Ctrl+C
        raise KeyboardInterrupt
    if ch == "\x04":  # Ctrl+D
        raise EOFError
    return ch


# ── Main menu (interactive) ──────────────────────────────────────────────────

#: Every mode is a first-class option; the two CF sub-routes (without / with
#: Worker) are explicit choices. 7 = Exit; 'q' works too.
_MENU_OPTIONS: tuple[tuple[str, str], ...] = (
    ("1", "Show current settings"),
    ("2", "Direct connection"),
    ("3", "SOCKS5 proxy"),
    ("4", "Cloudflare — without Worker (official endpoints)"),
    ("5", "Cloudflare — with Worker"),
    ("6", "Test connection"),
    ("7", "Exit"),
)


def _ask_choice() -> str:
    """
    The menu key: one keypress when a TTY allows it, line input otherwise
    (piped stdin keeps the menu scriptable/testable). Enter, space and
    non-character keys are ignored while waiting for a real choice.
    """
    print(f"{C.BOLD}  Your choice [1-{len(_MENU_OPTIONS)}]: {C.RESET}", end="", flush=True)
    while True:
        key = _read_key()
        if key is None:
            return input().strip()  # prompt is already printed — read the line bare
        if key == "" or key.isspace():
            continue
        print(key)  # raw mode doesn't echo, so show what was pressed
        return key


def _print_menu(conn: ConnectionSettings) -> None:
    _print_header(f"Connection Settings — Userbot (v{__version__})")
    print()
    print(f"  Active: {C.BOLD}{_describe(conn)}{C.RESET}")
    print()
    print(f"  {C.BOLD}Options:{C.RESET}")
    for key, label in _MENU_OPTIONS:
        print(f"    {C.WHITE}{key}{C.RESET}  {label}")
    print()


async def _run_menu() -> None:
    paths = Paths.from_base(BASE_DIR)

    while True:
        conn = load_connection_settings(paths)
        _warn_if_broken(paths)
        _print_menu(conn)
        try:
            choice = _ask_choice()
        except (KeyboardInterrupt, EOFError):
            print()
            _info("Goodbye.")
            return
        print()

        try:
            if choice == "1":
                _show_current(conn)
            elif choice == "2":
                _save(paths, _switch_mode(conn, "direct"))
            elif choice == "3":
                new_conn = _edit_socks5(conn)
                if new_conn is not None:
                    _save(paths, new_conn)
            elif choice == "4":
                # Explicit empty domain: clears the worker domain.
                _save(paths, _switch_mode(conn, "cf", cf_worker_domain=""))
            elif choice == "5":
                new_conn = _edit_cf_worker_domain(conn)
                if new_conn is not None:
                    _save(paths, new_conn)
            elif choice == "6":
                await _test_connection(conn)
            elif choice in ("7", "q", "Q"):
                _info("Goodbye.")
                return
            else:
                _err(f"Unknown option: '{choice}' — enter 1 to {len(_MENU_OPTIONS)}.")
        except (KeyboardInterrupt, EOFError):
            print()
            _warn("Operation cancelled.")
        except Exception as exc:  # one failing action must not close the menu
            if os.environ.get("TELEWEAVE_DEBUG"):
                raise
            _err(f"Unexpected error: {type(exc).__name__}: {exc}")
            _info("Set TELEWEAVE_DEBUG=1 for the full traceback.")


# ── Subcommands ──────────────────────────────────────────────────────────────

#: Printed for `--help` and unknown commands.
_USAGE = """Usage: python settings.py [command]

No command   interactive menu (single-keypress)

Commands:
  show                          print the current settings and exit
  set-direct                    switch to direct connection
  set-socks5 [host port [user] [pass]]
                                switch to SOCKS5 (prompts when args omitted)
  set-cf-no-worker              CF via Telegram's official endpoints
  set-cf-worker [domain]        CF via your relay Worker (prompts when
                                the domain is omitted)
  test                          live test of the active route
"""


def _command_set_socks5(paths: Paths, conn: ConnectionSettings, args: list[str]) -> int:
    """
    set-socks5 [host [port [user [pass]]]]
      host + port given → saved without prompting (user/pass default to empty);
      fewer → the rest is asked interactively.
    """
    if len(args) > 4:
        _err("Too many arguments.")
        print()
        print(_USAGE)
        return 2

    host = args[0] if args else None
    port: int | None = None
    user: str | None = None
    password: str | None = None

    if host is not None and _clean_socks_host(host) is None:
        _err(f"Invalid server address '{host}'. {_BAD_HOST_MSG}")
        return 2
    if len(args) >= 2:
        try:
            port = int(args[1])
        except ValueError:
            port = 0
        if not 1 <= port <= 65535:
            _err(f"Invalid port: '{args[1]}' — must be an integer between 1 and 65535.")
            return 2
        user = args[2] if len(args) > 2 else ""
        password = args[3] if len(args) > 3 else ""
        if password and not user:
            _err("Password requires a username. Please provide a username as the 4th argument.")
            return 2
        if password:
            _warn("A password on the command line can be seen by other users and in shell history; "
                  "run set-socks5 with no arguments to type it privately.")

    new_conn = _edit_socks5(conn, host=host, port=port, user=user, password=password)
    if new_conn is None:
        return 1
    return 0 if _save(paths, new_conn) else 1


async def _run_command(argv: list[str]) -> int:
    """Execute one subcommand; returns the process exit code."""
    cmd = argv[0]

    if cmd in ("--help", "-h", "help"):
        print(_USAGE)
        return 0

    paths = Paths.from_base(BASE_DIR)
    conn = load_connection_settings(paths)
    _warn_if_broken(paths)

    if cmd == "show":
        _show_current(conn)
        return 0
    if cmd == "set-direct":
        return 0 if _save(paths, _switch_mode(conn, "direct")) else 1
    if cmd == "set-cf-no-worker":
        return 0 if _save(paths, _switch_mode(conn, "cf", cf_worker_domain="")) else 1
    if cmd == "set-cf-worker":
        if len(argv) > 1:
            domain = clean_worker_domain(argv[1])
            if not domain:
                _err(f"Invalid domain: '{argv[1]}' — pass the bare hostname, no http://, no path.")
                return 2
            return 0 if _save(paths, _switch_mode(conn, "cf", cf_worker_domain=domain)) else 1
        new_conn = _edit_cf_worker_domain(conn)
        if new_conn is None:
            return 1
        return 0 if _save(paths, new_conn) else 1
    if cmd == "set-socks5":
        return _command_set_socks5(paths, conn, argv[1:])
    if cmd == "test":
        return 0 if await _test_connection(conn) else 1

    _err(f"Unknown command: '{cmd}'")
    print()
    print(_USAGE)
    return 2


def _raise_keyboard_interrupt(_signum: int, _frame: object) -> None:
    raise KeyboardInterrupt


def main() -> None:
    # asyncio.run() replaces the default SIGINT handler with one that only
    # cancels the main task — which a blocking input()/getpass() never sees,
    # so Ctrl+C at a prompt would be swallowed until Enter. An explicit
    # handler (equivalent to the default) stops asyncio from doing that.
    with contextlib.suppress(ValueError, OSError):  # not the main thread / unsupported
        signal.signal(signal.SIGINT, _raise_keyboard_interrupt)

    # Windows consoles and redirected pipes can default to legacy single-byte
    # code pages (cp1252/437), where the ✔/—/box-drawing characters raise
    # UnicodeEncodeError. Force UTF-8 so output never depends on the code page.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except (AttributeError, ValueError, OSError):
            pass

    if _color_enabled():
        _enable_windows_ansi()
    else:
        _disable_colors()

    argv = sys.argv[1:]
    try:
        if not argv:
            asyncio.run(_run_menu())
        else:
            sys.exit(asyncio.run(_run_command(argv)))
    except KeyboardInterrupt:
        print(f"\n{C.YELLOW}  Interrupted.{C.RESET}\n")
        sys.exit(130)
    except EOFError:
        _err("Input closed — there is no terminal to read from. Nothing was changed.")
        sys.exit(1)
    except Exception as exc:
        if os.environ.get("TELEWEAVE_DEBUG"):
            raise
        _err(f"Unexpected error: {type(exc).__name__}: {exc}")
        _info("Set TELEWEAVE_DEBUG=1 for the full traceback.")
        sys.exit(1)


if __name__ == "__main__":
    main()
