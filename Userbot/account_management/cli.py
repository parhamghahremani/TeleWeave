#!/usr/bin/env python3
"""
Userbot/account_management/cli.py  (was add_account.py at the repo root)
================================================================================
Interactive account manager for the Multi-Account Userbot.

Menu options:
  1) Add new account         - two ways to add: full login, or import
                                an existing string session (no login)
  2) Re-login account        - recreate session (backup taken first)
  3) Edit account details    - modify api_id / api_hash / phone / label / 2FA password
  4) Remove account          - delete account folder entirely
  5) List accounts           - show all accounts with status
  6) Verify session          - check if the account's session is valid
  7) Exit

Account schema (account.json):
  {
      "api_id":         12345678,
      "api_hash":       "abcdef...",
      "phone":          "+989123456789",
      "label":          "Personal Account",   <- optional nickname
  }

  NOTE (v3.2.15+): session_string is NO LONGER stored in account.json.
  Sessions are stored in sessions.json (accounts/N/sessions.json) as the
  single source of truth. This includes the active session, standby session,
  rotation metadata, and encrypted 2FA data.

  On every successful login (new account or re-login), the string session
  equivalent of the freshly-created file session is automatically derived
  and saved into sessions.json (active session). This does NOT create a
  new Telegram login/auth key by itself; it only serializes the auth key
  that the login step already created.
  the .session file is ever lost/corrupted, without repeating phone +
  code + 2FA.

Run:  python add_account.py   (a thin repo-root shim that calls main() here)

Migration notes:
- BASE_DIR now resolves two directories up from this file's new location
  (userbot/account_management/cli.py → userbot/account_management →
  userbot/) instead of one, since the file itself moved. It points at the
  exact same userbot/ directory — and therefore the exact same accounts/
  folder — as before the refactor.
- The header's version string previously hardcoded "v2.1.0+" as a string
  literal (a second, independent copy of the same number duplicated in
  the old core/client.py and userbot/__init__.py). It now imports the
  single canonical userbot.__version__ instead.
- Everything else -- every prompt, validation rule, retry count, and menu
  flow -- is unchanged, except where noted in the v3.1.3 section of
  CHANGELOG.md (string session support, richer session-status reporting,
  and the empty-account-folder cleanup fix).
================================================================================
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

from Userbot import __version__

# -- Session rotation imports (v3.2.15+) -----------------------------------------
from Userbot.core.session_rotator import SessionRotator, SessionRotatorConfig
from Userbot.core.session_store import SessionStore
from Userbot.core.creation_breaker import CreationBreaker
from Userbot.core.notifier import Notifier
from Userbot.core.health_monitor import HealthMonitor
from Userbot.config.loader import load_connection_settings
from Userbot.config.models import Paths, AccountConfig, TwoFaConfig
from Userbot.core.telegram_client import AccountClient
from Userbot.config.env import load_dotenv

# Load .env from project root (parent of userbot/) so a single .env serves the whole project
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
load_dotenv(PROJECT_ROOT / ".env")

# -- Enable ANSI colors on Windows 10+ ------------------------------------------
if sys.platform == "win32":
    os.system("")


# -- Paths ---------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent.parent  # → userbot/
ACCOUNTS_DIR = BASE_DIR / "accounts"

# -- Validation Constants ------------------------------------------------------
_PHONE_E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")
_API_HASH_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_API_ID_MIN = 1000
_API_ID_MAX = 99_999_999
_LABEL_MAX_LEN = 40
# Telethon StringSession values are base64-ish and, in practice, always
# well over 100 chars. This is just a sanity floor to catch obvious
# copy-paste mistakes (truncated/empty paste) before we ever try to
# connect with it — not a strict format check.
_SESSION_STRING_MIN_LEN = 50

# Network timeouts (seconds) - configurable via environment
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


_CONNECT_TIMEOUT = _env_float("LOGIN_CONNECT_TIMEOUT", 30.0)
_CODE_REQUEST_TIMEOUT = _env_float("LOGIN_CODE_TIMEOUT", 30.0)
_SIGNIN_TIMEOUT = _env_float("LOGIN_SIGNIN_TIMEOUT", 30.0)
_GET_ME_TIMEOUT = _env_float("LOGIN_GET_ME_TIMEOUT", 10.0)

# Max retries for user inputs
_MAX_RETRIES = _env_int("LOGIN_MAX_RETRIES", 5)


# -- Terminal Colors -----------------------------------------------------------
class C:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    CYAN = "\033[96m"
    WHITE = "\033[97m"
    BLUE = "\033[94m"
    MAGENTA = "\033[95m"


def _ok(msg: str) -> None:
    print(f"{C.GREEN}  [OK]  {msg}{C.RESET}")


def _err(msg: str) -> None:
    print(f"{C.RED}  [ERR]  {msg}{C.RESET}")


def _info(msg: str) -> None:
    print(f"{C.CYAN}  >>  {msg}{C.RESET}")


def _warn(msg: str) -> None:
    print(f"{C.YELLOW}  [!] {msg}{C.RESET}")


def _sep(char: str = "-", width: int = 70) -> None:
    print(f"{C.DIM}{char * width}{C.RESET}")


def _ask(prompt: str, default: str = "", secret: bool = False) -> str:
    """Safely ask user for input with optional secret mode."""
    suffix = f" [{default}]" if default else ""
    display = f"{C.BOLD}  {prompt}{suffix}: {C.RESET}"
    try:
        if secret:
            import getpass
            val = getpass.getpass(display)
        else:
            val = input(display).strip()
        return val or default
    except (KeyboardInterrupt, EOFError):
        print()
        raise


# -- Single-keypress input (run.bat-style, like settings_menu/cli.py) ------------

def _read_key() -> str:
    """
    ONE keypress, no Enter needed — the run.bat-style input.
    Returns '' when a raw keypress is impossible (no TTY:
    piped/redirected stdin, or the platform library is missing) so the
    caller can fall back to classic line input.

    Ctrl+C / Ctrl+D are translated to KeyboardInterrupt / EOFError:
    in raw mode the terminal no longer turns them into signals, and
    the existing cancellation handling relies on those exceptions.
    """
    if not sys.stdin.isatty():
        return ""
    if sys.platform == "win32":
        try:
            import msvcrt
        except ImportError:
            return ""
        try:
            ch = msvcrt.getwch()
            if ch in ("\x00", "\xe0"):
                msvcrt.getwch()  # arrow/function key: swallow the 2nd half
                return ""
        except (OSError, ValueError):
            return ""
    else:
        try:
            import termios
            import tty
        except ImportError:
            return ""
        try:
            fd = sys.stdin.fileno()
            old = termios.tcgetattr(fd)
            try:
                tty.setraw(fd)
                ch = sys.stdin.read(1)
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, old)
        except (termios.error, ValueError, OSError):
            return ""
    if ch == "\x03":  # Ctrl+C
        raise KeyboardInterrupt
    if ch == "\x04":  # Ctrl+D
        raise EOFError
    return ch


def _ask_choice() -> str:
    """
    The menu key: one keypress when a TTY allows it, line input
    otherwise (piped stdin keeps the menu scriptable/testable).
    """
    print(f"{C.BOLD}  Your choice [1-7]: {C.RESET}", end="", flush=True)
    key = _read_key()
    if key:
        print(key)  # raw mode doesn't echo, so show what was pressed
        return key
    # No TTY (or library missing): classic line input still works —
    # the prompt is already printed, so read the line bare.
    return input().strip()


def _confirm(prompt: str, default: bool = False) -> bool:
    """Ask for yes/no confirmation."""
    hint = "Y/n" if default else "y/N"
    try:
        reply = _ask(f"{prompt} ({hint})", default="y" if default else "n").lower()
        return reply in ("y", "yes", "1", "true")
    except (KeyboardInterrupt, EOFError):
        return False


# -- Validation Helpers --------------------------------------------------------

def _validate_api_id(raw: str) -> int | None:
    try:
        api_id = int(raw)
        if not (_API_ID_MIN <= api_id <= _API_ID_MAX):
            return None
        return api_id
    except (ValueError, TypeError):
        return None


def _validate_api_hash(raw: str) -> str | None:
    raw = raw.strip()
    if _API_HASH_RE.match(raw):
        return raw
    return None


def _normalize_phone(raw: str) -> str | None:
    """Normalize phone number to E.164 format."""
    raw = re.sub(r"[\s\-\(\)]", "", raw)
    if raw.startswith("00"):
        raw = "+" + raw[2:]
    elif not raw.startswith("+"):
        raw = "+" + raw

    if _PHONE_E164_RE.match(raw):
        return raw
    return None


def _validate_label(raw: str) -> str:
    """
    Validate and normalize label (nickname).
    - Strips leading/trailing whitespace
    - Truncates to _LABEL_MAX_LEN characters
    - Returns empty string if invalid
    """
    label = raw.strip()
    # Remove control characters
    label = re.sub(r"[\x00-\x1f\x7f]", "", label)
    if len(label) > _LABEL_MAX_LEN:
        label = label[:_LABEL_MAX_LEN]
    return label


# -- Account Helpers -----------------------------------------------------------

def _next_index() -> int:
    """Return the next available account slot number."""
    ACCOUNTS_DIR.mkdir(exist_ok=True)
    existing = [
        int(p.name)
        for p in ACCOUNTS_DIR.iterdir()
        if p.is_dir() and p.name.isdigit()
    ]
    return max(existing, default=0) + 1


def _all_account_dirs() -> list[Path]:
    ACCOUNTS_DIR.mkdir(exist_ok=True)
    return sorted(
        [p for p in ACCOUNTS_DIR.iterdir() if p.is_dir() and p.name.isdigit()],
        key=lambda p: int(p.name),
    )


def _read_cfg(folder: Path) -> dict | None:
    cfg_file = folder / "account.json"
    if not cfg_file.exists():
        return None
    try:
        return json.loads(cfg_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def _write_cfg(folder: Path, cfg: dict) -> bool:
    """Atomically write account.json via helpers/utils.py::write_json_file_atomic."""
    # v3.1.10: this used to be a hand-rolled copy of the same temp-file +
    # rename pattern that write_json_file_atomic() already provides (and that
    # every module's settings writer shares) — two implementations of a
    # safety-critical routine is how they drift apart. The on-disk result is
    # unchanged: indent=2, UTF-8, ensure_ascii=False, and the same
    # `account.json.tmp` temp name (via tmp_suffix — the helper's default
    # would have produced `account.tmp`).
    #
    # The import is deliberately lazy. helpers/utils.py imports Telethon at
    # module level, while this CLI has always started — and shown _login()'s
    # friendly "telethon is not installed" message — without it; a top-level
    # import would turn a missing dependency into a raw traceback before any
    # menu appears. `pip install -r requirements.txt` is the right hint for
    # both causes: a missing package and an out-of-range Telethon version.
    try:
        from Userbot.helpers.utils import write_json_file_atomic
    except ImportError as exc:
        _err(
            "Cannot write account.json — a Python dependency failed to "
            f"import ({exc}). Try: pip install -r requirements.txt"
        )
        return False

    # sessions.json is the single source of truth for sessions (v3.2.15+)
    # account.json should NOT store session_string or rotation
    # two_fa IS stored in account.json as plaintext for automated standby creation (v3.2.15+)
    filtered_cfg = {k: v for k, v in cfg.items() if k not in ("session_string", "rotation", "has_2fa")}

    write_err = write_json_file_atomic(
        folder / "account.json", filtered_cfg, indent=2, tmp_suffix=".json.tmp"
    )
    if write_err is not None:
        _err(f"Failed to write account.json: {write_err}")
        return False
    return True


def _backup_cfg(folder: Path) -> Path | None:
    """Create a timestamped backup of account.json before modifications."""
    cfg_file = folder / "account.json"
    if not cfg_file.exists():
        return None
    try:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = folder / f"account.json.backup_{ts}"
        shutil.copy2(cfg_file, backup)
        return backup
    except OSError as exc:
        _warn(f"Could not create backup: {exc}")
        return None


def _session_files(account_dir: Path) -> list[Path]:
    """Return all session-related files (handles WAL/SHM modes)."""
    files = []
    for ext in (".session", ".session-journal", ".session-shm", ".session-wal"):
        p = account_dir / f"session{ext}"
        if p.exists():
            files.append(p)
    return files


def _has_file_session(account_dir: Path) -> bool:
    """True if the main session.session file exists (the file the client
    actually needs — journal/shm/wal are just SQLite side-files)."""
    return (account_dir / "session.session").exists()


async def _has_string_session(account_dir: Path) -> bool:
    """True if sessions.json carries a non-empty active session_string."""
    from Userbot.core.session_store import SessionStore
    import re
    match = re.search(r'[/\\]accounts[/\\](\d+)', str(account_dir))
    if match:
        idx = int(match.group(1))
        store = SessionStore(account_dir, idx)
        doc = await store.load()
        if doc and doc.active and doc.active.string:
            return True
    return False


async def _session_status(account_dir: Path, cfg: dict | None) -> tuple[str, bool]:
    """
    Build a short colored status tag describing what login material this
    account has available, and whether it has *any* usable session at all.

    Four possible states:
      - both file + string session  -> most resilient, "[OK] file+string"
      - file session only            -> "[OK] file"
      - string session only          -> "[OK] string" (no local .session yet;
                                         one will be created on next start)
      - neither                      -> "[WAIT] no session"
    """
    has_file = _has_file_session(account_dir)
    has_string = await _has_string_session(account_dir)

    if has_file and has_string:
        return f"{C.GREEN}[OK] file+string{C.RESET}", True
    if has_file:
        return f"{C.GREEN}[OK] file{C.RESET}", True
    if has_string:
        return f"{C.GREEN}[OK] string{C.RESET}", True
    return f"{C.YELLOW}[WAIT] no session{C.RESET}", False


async def _verify_session_with_telegram(cfg: dict, account_dir: Path, index: int) -> tuple[bool, str | None]:
    """
    Actually verify the session with Telegram by connecting and checking authorization.
    Returns (is_valid, error_message).
    """
    try:
        from telethon import errors as tl_errors
    except ImportError:
        return False, "telethon not installed"

    client = _build_client(cfg, account_dir, index)
    try:
        await asyncio.wait_for(client.connect(), timeout=_CONNECT_TIMEOUT)
        authorized = await asyncio.wait_for(client.is_user_authorized(), timeout=_GET_ME_TIMEOUT)
        if not authorized:
            return False, "Not authorized"
        me = await asyncio.wait_for(client.get_me(), timeout=_GET_ME_TIMEOUT)
        return True, None
    except tl_errors.AuthKeyError as exc:
        return False, f"Auth key error: {exc}"
    except TimeoutError:
        return False, "Timeout"
    except Exception as exc:
        return False, str(exc)
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


# -- Display -------------------------------------------------------------------

def _print_header(title: str) -> None:
    print()
    _sep("=")
    print(f"{C.BOLD}{C.CYAN}  {title}{C.RESET}")
    _sep("=")
    print()


def _format_label(label: str | None, phone: str) -> str:
    """Format label for display, falling back to phone."""
    if label:
        return label
    # Fallback: use last 4 digits of phone for compact display
    if phone and phone != "N/A":
        return f"({phone[-4:]})"
    return "-"


async def _list_accounts(verbose: bool = True) -> list[Path]:
    """List all accounts with status, session info, and label."""
    dirs = _all_account_dirs()
    if not dirs:
        _warn("No accounts found.")
        return dirs

    if verbose:
        # Dynamic column widths based on content
        print(f"\n{C.BOLD}  {'#':<4} {'Label':<20} {'Phone':<18} {'API ID':<12} {'Session'}{C.RESET}")
        _sep()

        for d in dirs:
            cfg = _read_cfg(d)
            sess_tag, _has_any = await _session_status(d, cfg)

            if cfg:
                phone = cfg.get("phone", "N/A")
                api_id = str(cfg.get("api_id", "N/A"))
                label = cfg.get("label", "") or ""

                # Colorize label: cyan if set, dim if fallback
                if label:
                    label_display = f"{C.CYAN}{label[:18]}{C.RESET}"
                    # Pad to 20 chars accounting for ANSI codes
                    padding = 20 - len(label[:18])
                    label_display += " " * padding
                else:
                    fallback = _format_label("", phone)
                    label_display = f"{C.DIM}{fallback[:18]}{C.RESET}"
                    padding = 20 - len(fallback[:18])
                    label_display += " " * padding

                print(f"  {d.name:<4} {label_display} {phone:<18} {api_id:<12} {sess_tag}")
            else:
                print(f"  {d.name:<4} {C.RED}missing or broken account.json{C.RESET}")

        print()

    return dirs


# -- Collect Account Info ------------------------------------------------------

def _collect_info(index: int, existing: dict | None = None) -> dict | None:
    """
    Interactively collect account info with retry loops and validation.
    Returns dict with api_id/api_hash/phone/label, or None if user cancels.
    """
    _print_header(
        f"{'[EDIT] Edit' if existing else '[NEW] New'} Account #{index}"
    )
    if not existing:
        _info("Get your credentials at https://my.telegram.org/apps")
        print()

    # ── api_id ──────────────────────────────────────────────────────
    api_id = None
    default_id = str(existing.get("api_id", "")) if existing else ""
    for attempt in range(1, _MAX_RETRIES + 1):
        raw = _ask("api_id", default=default_id)
        api_id = _validate_api_id(raw)
        if api_id is not None:
            break
        _err(
            f"api_id must be an integer between {_API_ID_MIN:,} and "
            f"{_API_ID_MAX:,}. (Attempt {attempt}/{_MAX_RETRIES})"
        )
    else:
        _err("Too many invalid attempts. Aborting.")
        return None

    # ── api_hash ────────────────────────────────────────────────────
    api_hash = None
    default_hash = existing.get("api_hash", "") if existing else ""
    for attempt in range(1, _MAX_RETRIES + 1):
        raw = _ask("api_hash", default=default_hash)
        api_hash = _validate_api_hash(raw)
        if api_hash is not None:
            break
        _err(
            "api_hash must be exactly 32 hexadecimal characters. "
            f"(Attempt {attempt}/{_MAX_RETRIES})"
        )
    else:
        _err("Too many invalid attempts. Aborting.")
        return None

    # ── phone ───────────────────────────────────────────────────────
    phone = None
    default_phone = existing.get("phone", "") if existing else ""
    for attempt in range(1, _MAX_RETRIES + 1):
        raw = _ask("Phone number (e.g. +989123456789)", default=default_phone)
        phone = _normalize_phone(raw)
        if phone is not None:
            break
        _err(
            "Phone must be in E.164 format (7-15 digits after +). "
            f"(Attempt {attempt}/{_MAX_RETRIES})"
        )
    else:
        _err("Too many invalid attempts. Aborting.")
        return None

    # ── label (nickname) ────────────────────────────────────────────
    # Optional field — user can skip with Enter
    default_label = existing.get("label", "") if existing else ""
    print()
    _info(f"Label (nickname) is optional. Press Enter to {'keep current' if existing else 'skip'}.")
    _info(f"Used to identify this account easily (max {_LABEL_MAX_LEN} chars).")
    raw_label = _ask("Label / Nickname", default=default_label)
    label = _validate_label(raw_label)
    if raw_label and not label:
        _warn("Label was empty after cleanup. Label will not be set.")

    # ── Summary ─────────────────────────────────────────────────────
    print()
    _ok(f"api_id   : {api_id}")
    _ok(f"api_hash : {api_hash[:6]}…{api_hash[-4:]}")
    _ok(f"phone    : {phone}")
    if label:
        _ok(f"label    : {label}")
    else:
        _info("label    : (not set)")
    print()

    return {
        "api_id": api_id,
        "api_hash": api_hash,
        "phone": phone,
        "label": label,
    }


# -- Telegram Login --------------------------------------------------------------

def _build_client(cfg: dict, account_dir: Path, account_index: int | None = None):
    """
    Build a TelegramClient for this account.

    Priority:
    1. Active session from sessions.json (if present)
    2. Fall back to file-based session at accounts/N/session.session

    account.json NO LONGER stores session_string — sessions.json is the single source of truth.

    v3.2.7: honors the system-wide connection mode (data/connection.json)
    exactly like the long-lived bot clients do — adding an account must
    work through the same route the bot itself uses (the owner's explicit
    requirement: the connection setting is system-wide, no exceptions,
    including the login/verify flow). Direct mode reproduces the
    pre-3.2.7 constructor call byte-for-byte.

    Raises ImportError if telethon is not installed (caller handles it).
    """
    from telethon import TelegramClient
    from telethon.network.connection import ConnectionTcpAbridged

    from Userbot.config.loader import load_connection_settings
    from Userbot.config.models import Paths
    from Userbot.core.connection_selector import connection_mode_kwargs

    # Try to get active session from sessions.json (single source of truth)
    session_string = ""
    if account_index is not None:
        try:
            import json
            sessions_file = account_dir / "sessions.json"
            if sessions_file.exists():
                data = json.loads(sessions_file.read_text(encoding="utf-8"))
                if data.get("active") and data["active"].get("string"):
                    candidate = data["active"]["string"]
                    # sessions.json is the single source of truth - if present, it's valid
                    if candidate:
                        session_string = candidate
        except Exception:
            pass  # Fall back to file-based session

    if session_string:
        from telethon.sessions import StringSession
        session = StringSession(session_string)
    else:
        session = str(account_dir / "session")

    conn = load_connection_settings(Paths.from_base(BASE_DIR))

    kwargs = {
        # v3.1.10 note: the long-lived bot client (core/telegram_client.py)
        # uses ConnectionTcpFull (checksummed); this short-lived login/verify
        # client uses the lighter Abridged transport. Both are standard MTProto
        # transports the server accepts. The audit found no documented reason
        # for the difference and left it alone rather than unify: changing how
        # the login flow connects cannot be verified without a live account.
        "connection": ConnectionTcpAbridged,
    }
    # v3.2.7: mode selection overrides the default Abridged transport and
    # may add a "proxy" kwarg (socks5). cf mode is Phase 3/4 — until it
    # lands, connection_mode_kwargs() raises a clear RuntimeError if the
    # user has somehow selected cf in connection.json by hand.
    kwargs.update(connection_mode_kwargs(conn, default_connection=ConnectionTcpAbridged))

    return TelegramClient(
        session,
        cfg["api_id"],
        cfg["api_hash"],
        **kwargs,
    )


async def _save_string_session(cfg: dict, account_dir: Path, client) -> str | None:
    """
    Derive the StringSession equivalent of `client`'s current (already
    authorized) session and persist it into sessions.json (active slot).

    This does NOT talk to Telegram and does NOT create a new auth key —
    it only serializes the auth key the current session already holds.
    Safe to call after any successful login/re-login. Returns the string
    on success, or None if it could not be saved (non-fatal either way;
    the file-based session still works normally).
    """
    try:
        from telethon.sessions import StringSession
        session_string = StringSession.save(client.session)
    except Exception as exc:
        _warn(f"Could not derive string session (non-fatal): {exc}")
        return None

    # Save to sessions.json (single source of truth for sessions) - MUST await to ensure it's persisted
    import re
    match = re.search(r'[/\\]accounts[/\\](\d+)', str(account_dir))
    if match:
        idx = int(match.group(1))
        from Userbot.core.session_store import SessionStore
        store = SessionStore(account_dir, idx)
        await store.set_active(session_string)

    return session_string


async def _login(index: int, cfg: dict, account_dir: Path) -> bool:
    """Connect to Telegram and authenticate. Returns True on success."""
    return await _login_with_2fa(index, cfg, account_dir, "")


async def _login_with_2fa(index: int, cfg: dict, account_dir: Path, two_fa_password: str = "") -> bool:
    """Connect to Telegram and authenticate with optional pre-stored 2FA password. Returns True on success."""
    try:
        from telethon import errors as tl_errors
    except ImportError:
        _err("telethon is not installed. Run: pip install telethon")
        return False

    label_or_phone = cfg.get("label") or cfg.get("phone", "?")
    print()
    _sep()
    _info(f"Connecting to Telegram for account #{index} ({label_or_phone})....")
    _sep()
    print()

    # CRITICAL: Clear the active session from sessions.json BEFORE building client
    # so _build_client() doesn't try to use the old auth key (causes AuthKeyDuplicatedError)
    # when connecting from a different IP (Cloudflare Worker vs local)
    from Userbot.core.session_store import SessionStore
    store = SessionStore(account_dir, index)
    await store.set_active("")

    client = _build_client(cfg, account_dir, index)

    try:
        # ── Step 1: Connect with timeout ────────────────────────────
        _info(f"[1/6] Connecting to Telegram...")
        try:
            await asyncio.wait_for(client.connect(), timeout=_CONNECT_TIMEOUT)
            _ok("Connected to Telegram")
        except TimeoutError:
            _err(f"Connection timed out after {_CONNECT_TIMEOUT}s. Check your network.")
            return False
        except Exception as exc:
            _err(f"Connection failed: {exc}")
            return False

        # ── Step 2: Already authorized? ─────────────────────────────
        _info("[2/6] Checking authorization...")
        try:
            authorized = await asyncio.wait_for(
                client.is_user_authorized(), timeout=_GET_ME_TIMEOUT
            )
        except TimeoutError:
            _err("Authorization check timed out.")
            return False

        if authorized:
            try:
                me = await asyncio.wait_for(client.get_me(), timeout=_GET_ME_TIMEOUT)
                _ok(f"Session already exists - {me.first_name} (ID: {me.id})")
            except Exception as exc:
                _warn(f"Authorized but couldn't fetch user info: {exc}")
            await _save_string_session(cfg, account_dir, client)
            return True

        # ── Step 3: Send code with retry ────────────────────────────
        _info(f"[3/6] Sending verification code to {cfg['phone']}...")
        code_request_ok = False
        for attempt in range(1, _MAX_RETRIES + 1):
            try:
                await asyncio.wait_for(
                    client.send_code_request(cfg["phone"]),
                    timeout=_CODE_REQUEST_TIMEOUT,
                )
                code_request_ok = True
                break
            except tl_errors.FloodError as exc:
                # v3.2.2 (B-01): the whole flood family, not just
                # FloodWaitError. A FloodPremiumWaitError used to fall into
                # the generic `except Exception` below and abort the login
                # with "Failed to send code" instead of waiting out the
                # rate limit.
                wait = int(getattr(exc, "seconds", 0) or 0) or 1
                _warn(f"Telegram rate-limited. Waiting {wait}s...")
                await asyncio.sleep(wait)
            except tl_errors.PhoneNumberInvalidError:
                _err("Phone number is not registered with Telegram.")
                return False
            except TimeoutError:
                _warn(f"Code request timed out. (Attempt {attempt}/{_MAX_RETRIES})")
            except Exception as exc:
                _err(f"Failed to send code: {exc}")
                return False

        if not code_request_ok:
            _err("Could not send verification code after multiple attempts.")
            return False

        _ok("Verification code sent successfully")

        # ── Step 4: Enter code with retry ───────────────────────────
        _info("[4/6] Waiting for verification code...")
        code = ""
        # v3.1.10: this loop had no "did it actually succeed?" guard, unlike
        # Step 3 above (`code_request_ok`) and Step 5 below (`password_ok`).
        # Any sequence of attempts that used up every retry without reaching
        # a `return False` branch — five non-digit entries, five sign-in
        # timeouts, or any mix of the two (the PhoneCodeInvalidError guard
        # below only fires when the LAST attempt is itself the invalid one) —
        # simply fell off the end of the loop and continued into Step 5, which
        # then asked for a 2FA password for an account that never got past the
        # code stage. `code_accepted` is set only where the code really was
        # accepted: a successful sign-in, or SessionPasswordNeededError (the
        # code was fine; the account additionally has 2FA, handled in Step 5).
        code_accepted = False
        for attempt in range(1, _MAX_RETRIES + 1):
            code = _ask("Verification code (spaces allowed)").replace(" ", "")
            if not code or not code.isdigit():
                _err(f"Code must contain only digits. (Attempt {attempt}/{_MAX_RETRIES})")
                continue

            try:
                await asyncio.wait_for(
                    client.sign_in(cfg["phone"], code),
                    timeout=_SIGNIN_TIMEOUT,
                )
                code_accepted = True
                _ok("Verification code accepted")
                break
            except tl_errors.SessionPasswordNeededError:
                code_accepted = True
                _ok("Verification code accepted, 2FA required")
                break
            except tl_errors.PhoneCodeInvalidError:
                _err(f"Invalid code. (Attempt {attempt}/{_MAX_RETRIES})")
                if attempt == _MAX_RETRIES:
                    _err("Too many invalid code attempts.")
                    return False
            except tl_errors.PhoneCodeExpiredError:
                _err("Code has expired. Please run this script again to request a new code.")
                return False
            except TimeoutError:
                _err(f"Sign-in timed out. (Attempt {attempt}/{_MAX_RETRIES})")
            except Exception as exc:
                _err(f"Sign-in failed: {exc}")
                return False

        if not code_accepted:
            _err("Could not verify the login code after multiple attempts.")
            return False

        # ── Step 5: 2FA password (if needed) with retry ─────────────
        _info("[5/6] Checking authorization...")
        try:
            authorized = await asyncio.wait_for(
                client.is_user_authorized(), timeout=_GET_ME_TIMEOUT
            )
        except Exception:
            authorized = False

        if not authorized:
            print()
            _warn("Two-step verification (2FA) is enabled.")
            _info("[5/6] 2FA required - entering password...")
            password_ok = False

            # If we have a stored 2FA password, try it automatically first
            if two_fa_password:
                _info("Trying stored 2FA password...")
                try:
                    await asyncio.wait_for(
                        client.sign_in(password=two_fa_password),
                        timeout=_SIGNIN_TIMEOUT,
                    )
                    _ok("2FA password from vault worked!")
                    password_ok = True
                except tl_errors.PasswordHashInvalidError:
                    _warn("Stored 2FA password failed - please enter manually.")
                except Exception as exc:
                    _warn(f"Stored 2FA password error: {exc} - please enter manually.")

            # If automated 2FA failed or not available, prompt user
            if not password_ok:
                _info("[6/6] Entering 2FA password...")
                for attempt in range(1, _MAX_RETRIES + 1):
                    password = _ask("2FA password")
                    if not password:
                        _err("Password cannot be empty.")
                        continue
                    try:
                        await asyncio.wait_for(
                            client.sign_in(password=password),
                            timeout=_SIGNIN_TIMEOUT,
                        )
                        password_ok = True
                        _ok("2FA password accepted")
                        # Store the working password directly in account.json for automated rotation
                        cfg["two_fa"] = {"password": password}
                        if not _write_cfg(account_dir, cfg):
                            _warn("Failed to save 2FA password to account.json")
                        else:
                            _ok("2FA password stored in account.json for automated session rotation.")
                        break
                    except tl_errors.PasswordHashInvalidError:
                        _err(f"Wrong password. (Attempt {attempt}/{_MAX_RETRIES})")
                    except TimeoutError:
                        _err(f"Password sign-in timed out. (Attempt {attempt}/{_MAX_RETRIES})")
                    except Exception as exc:
                        _err(f"Password sign-in failed: {exc}")

            if not password_ok:
                _err("Could not verify 2FA password.")
                return False

        # ── Step 6: Success ─────────────────────────────────────────
        _info("[6/6] Finalizing login...")
        try:
            me = await asyncio.wait_for(client.get_me(), timeout=_GET_ME_TIMEOUT)
            _ok(f"Login successful - {me.first_name} (ID: {me.id})")
            # Save user_id to account.json for per-account notifier
            cfg.setdefault("two_fa", {})["user_id"] = me.id
            if not _write_cfg(account_dir, cfg):
                _warn("Failed to save user_id to account.json")
        except Exception as exc:
            _warn(f"Login succeeded but couldn't fetch user info: {exc}")

        # Derive the string-session equivalent of the fresh login.
        # Does not create another auth key - just serializes the one just created.
        session_string = await _save_string_session(cfg, account_dir, client)

        return True

    except KeyboardInterrupt:
        print()
        _warn("Login cancelled by user.")
        return False

    except Exception as exc:
        _err(f"Unexpected error: {exc}")
        return False

    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


# -- Menu Actions ---------------------------------------------------------------

def _cleanup_if_empty(account_dir: Path) -> None:
    """
    Remove account_dir if it exists and is completely empty.

    Used to clean up after a cancelled "Add new account" flow so that an
    aborted attempt never leaves behind a dangling empty folder that
    would otherwise show up as a phantom account (e.g. "accounts/3/"
    with nothing in it) in the list/menu screens.

    Safe to call unconditionally — silently does nothing if the folder
    is missing, non-empty, or can't be removed for some reason (e.g. a
    permissions issue); this is best-effort cleanup, never a hard error.
    """
    try:
        if account_dir.exists() and account_dir.is_dir() and not any(account_dir.iterdir()):
            account_dir.rmdir()
    except OSError:
        pass


async def _get_session_string(account_dir: Path) -> str:
    """Get session_string from sessions.json (active session) or file-based session."""
    # Try sessions.json active session first (single source of truth)
    from Userbot.core.session_store import SessionStore
    import re
    # Extract account index from directory name (works with both / and \)
    match = re.search(r'[/\\]accounts[/\\](\d+)', str(account_dir))
    if match:
        idx = int(match.group(1))
        store = SessionStore(account_dir, idx)
        doc = await store.load()
        if doc and doc.active and doc.active.string:
            return doc.active.string
    # Fallback: extract from file-based session (no connection needed)
    cfg = _read_cfg(account_dir)
    if cfg and _has_file_session(account_dir):
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        client = TelegramClient(str(account_dir / "session"), cfg["api_id"], cfg["api_hash"])
        return StringSession.save(client.session)
    return ""


async def _setup_rotation_for_account(index: int, account_dir: Path, session_string: str = None) -> None:
    """
    Mandatory session rotation setup for an account.
    - Checks 2FA password in account.json for automated standby creation
    - Triggers automatic standby creation via SessionRotator
    """
    print()
    _warn("Session rotation is MANDATORY for all accounts (v3.2.15+).")
    _info("2FA password is stored directly in account.json for automated standby creation.")
    print()

    # Use provided session_string or fetch from sessions.json (single source of truth)
    if session_string is None:
        session_string = await _get_session_string(account_dir)

    # Ensure sessions.json exists with the active session
    store = SessionStore(account_dir, index)
    await store.ensure_exists(active_string=session_string)

    # Check if 2FA is configured in account.json
    cfg = _read_cfg(account_dir)
    has_2fa = cfg and cfg.get("two_fa", {}).get("password")

    if has_2fa:
        _ok("2FA password found in account.json - automated standby creation enabled.")
    else:
        _warn("No 2FA password configured. Standby creation will require manual 2FA entry.")
        _info("Run Re-login (option 2) with 2FA to store the password for automation.")

    # Now trigger automatic standby creation via SessionRotator (non-blocking)
    try:
        # Build minimal AccountConfig for rotator
        if not cfg:
            _warn("Could not read account config for rotation setup.")
            return

        # Build the same objects composition_root.py builds
        # Get active session from sessions.json (single source of truth)
        session_string = await _get_session_string(account_dir)
        # Load 2FA config from account.json
        two_fa_cfg = TwoFaConfig()
        if cfg.get("two_fa"):
            two_fa_cfg = TwoFaConfig(password=cfg["two_fa"].get("password", ""))

        acc_cfg = AccountConfig(
            index=index,
            account_dir=account_dir,
            session_path=str(account_dir / "session"),
            api_id=cfg["api_id"],
            api_hash=cfg["api_hash"],
            phone=cfg.get("phone", ""),
            log_file=str(account_dir / "account.log"),
            settings_dir=Paths.from_base(BASE_DIR).settings / str(index),
            session_string=session_string,
            two_fa=two_fa_cfg,
        )

        session_store = SessionStore(account_dir, index)
        rot_config = SessionRotatorConfig(
            max_creations_per_24h=2,
            probe_interval_s=0,
            code_timeout_s=90.0,
        )
        breaker = CreationBreaker(max_creations_per_24h=2)
        notifier = Notifier()
        health_monitor = HealthMonitor(account_dir, index, session_store)
        conn_settings = load_connection_settings(Paths.from_base(BASE_DIR))
        ac = AccountClient(acc_cfg, conn_settings)

        # Load breaker state
        doc = await session_store.load()
        if doc and doc.breaker:
            breaker.load_state(doc.breaker)

        session_rotator = SessionRotator(
            cfg=acc_cfg,
            store=session_store,
            ac=ac,
            breaker=breaker,
            notifier=notifier,
            rotation_config=rot_config,
            health_monitor=health_monitor,
            reconnector=None,
        )

        _info("Creating NEW standby session (different auth key)...")
        # Fire-and-forget background standby creation (non-blocking)
        try:
            asyncio.create_task(session_rotator._create_standby_background())
            _ok("Standby creation started in background.")
        except Exception as exc:
            _warn(f"Standby creation will happen on bot startup: {exc}")
        await health_monitor.update()

    except Exception as exc:
        _warn(f"Standby creation will happen on bot startup: {exc}")


async def _action_add() -> None:
    """
    Option 1: Add a brand-new account.

    Offers two independent ways to add an account:
      1) Full login  — phone + verification code (+ 2FA if enabled).
                        Talks to Telegram and creates a new auth key.
      2) String session — paste an existing Telethon StringSession you
                        already have (e.g. backed up from another
                        account.json, or generated elsewhere). No new
                        login/auth key is created; the account is simply
                        verified and registered.
    """
    _print_header("Add New Account")
    print(f"  {C.BOLD}How do you want to add this account?{C.RESET}")
    print(f"    {C.WHITE}1{C.RESET}  Full login (phone + code, new session)")
    print(f"    {C.WHITE}2{C.RESET}  Import existing string session (no login)")
    print(f"    {C.WHITE}3{C.RESET}  Cancel")
    print()

    try:
        choice = _ask("Choice", default="1")
    except (KeyboardInterrupt, EOFError):
        print()
        _info("Add cancelled.")
        return

    print()

    if choice == "1":
        await _action_add_full()
    elif choice == "2":
        await _action_add_string()
    elif choice == "3":
        _info("Add cancelled.")
    else:
        _err(f"Unknown choice: '{choice}'.")


async def _action_add_full() -> None:
    """Add-flow 1: create account.json, then run the full interactive login."""
    index = _next_index()
    account_dir = ACCOUNTS_DIR / str(index)
    account_dir.mkdir(parents=True, exist_ok=True)

    # Ensure sessions.json exists for all accounts AFTER account_dir is created
    await _ensure_sessions_json_for_all()

    try:
        cfg = _collect_info(index)
        if cfg is None:
            return

        if not _write_cfg(account_dir, cfg):
            return

        _ok(f"Saved accounts/{index}/account.json")
        print()

        if _confirm("Create session now?", default=True):
            success = await _login(index, cfg, account_dir)
            if success:
                print()
                _sep("=")
                print(f"{C.GREEN}{C.BOLD}  Account #{index} added successfully!{C.RESET}")
                _sep("=")
                print(f"  [DIR]  Path : accounts/{index}/")
                print(f"  [PHN]  Phone: {cfg['phone']}")
                if cfg.get("label"):
                    print(f"  [LBL]   Label: {cfg['label']}")
                print()

                # v3.2.15+: Mandatory session rotation setup (2FA stored in account.json for auto standby)
                print(f"  {C.CYAN}Setting up session rotation (mandatory)...{C.RESET}")
                # session_string was already saved to sessions.json via _login's save
                await _setup_rotation_for_account(index, account_dir)
            else:
                _warn(f"Account #{index} saved but session was not created.")
                _info("Run this script again and choose option 2 to retry login.")
        else:
            _info(f"Account #{index} saved. Run this script again to create the session.")
    finally:
        # Runs on every exit path — normal return, cancelled input, or a
        # raised KeyboardInterrupt/EOFError from anywhere inside
        # _collect_info() — so a folder created above never survives
        # empty. If account.json was written, the folder is non-empty
        # and this is a no-op.
        _cleanup_if_empty(account_dir)


async def _action_add_string() -> None:
    """
    Add-flow 2: register an account from an existing Telethon
    StringSession, with no phone/code/2FA login step at all.

    api_id/api_hash and string session are required. Phone number and name
    are fetched automatically from Telegram after connecting (via
    get_me()) so the user doesn't have to re-type anything they've
    already authenticated with — the phone field is only ever used
    for display/reference in this project, never for a new sign-in.
    """
    index = _next_index()
    account_dir = ACCOUNTS_DIR / str(index)
    account_dir.mkdir(parents=True, exist_ok=True)

    # Ensure sessions.json exists for all accounts AFTER account_dir is created
    await _ensure_sessions_json_for_all()

    try:
        _print_header(f"[NEW] New Account #{index} - String Session Import")
        print()

        # ── api_id ──────────────────────────────────────────────────
        api_id = None
        for attempt in range(1, _MAX_RETRIES + 1):
            raw = _ask("api_id")
            api_id = _validate_api_id(raw)
            if api_id is not None:
                break
            _err(
                f"api_id must be an integer between {_API_ID_MIN:,} and "
                f"{_API_ID_MAX:,}. (Attempt {attempt}/{_MAX_RETRIES})"
            )
        else:
            _err("Too many invalid attempts. Aborting.")
            return

        # ── api_hash ────────────────────────────────────────────────
        api_hash = None
        for attempt in range(1, _MAX_RETRIES + 1):
            raw = _ask("api_hash")
            api_hash = _validate_api_hash(raw)
            if api_hash is not None:
                break
            _err(
                "api_hash must be exactly 32 hexadecimal characters. "
                f"(Attempt {attempt}/{_MAX_RETRIES})"
            )
        else:
            _err("Too many invalid attempts. Aborting.")
            return

        # ── session_string ──────────────────────────────────────────
        session_string = None
        for attempt in range(1, _MAX_RETRIES + 1):
            raw = _ask("String session").strip()
            if len(raw) >= _SESSION_STRING_MIN_LEN:
                session_string = raw
                break
            _err(
                f"That doesn't look like a valid string session (too short). "
                f"(Attempt {attempt}/{_MAX_RETRIES})"
            )
        else:
            _err("Too many invalid attempts. Aborting.")
            return

        # ── label (nickname, optional) ─────────────────────────────
        print()
        _info(f"Label (nickname) is optional. Press Enter to skip (max {_LABEL_MAX_LEN} chars).")
        label = _validate_label(_ask("Label / Nickname"))

        # session_string is NOT saved to account.json
        # It will be saved to sessions.json via _setup_rotation_for_account
        cfg = {
            "api_id": api_id,
            "api_hash": api_hash,
            "phone": "",  # filled in automatically below, on success
            "label": label,
        }

        # ── Connect and verify the string session actually works ────
        try:
            from telethon import errors as tl_errors
        except ImportError:
            _err("telethon is not installed. Run: pip install telethon")
            return

        print()
        _info(f"Connecting to Telegram for account #{index} to verify the session...")
        client = _build_client(cfg, account_dir, index)

        try:
            await asyncio.wait_for(client.connect(), timeout=_CONNECT_TIMEOUT)

            try:
                authorized = await asyncio.wait_for(
                    client.is_user_authorized(), timeout=_GET_ME_TIMEOUT
                )
            except TimeoutError:
                _err("Authorization check timed out.")
                return

            if not authorized:
                _err(
                    "This string session is not authorized (expired, revoked, "
                    "or logged out). Please generate/obtain a fresh one."
                )
                return

            try:
                me = await asyncio.wait_for(client.get_me(), timeout=_GET_ME_TIMEOUT)
                cfg["phone"] = f"+{me.phone}" if me.phone else ""
                _ok(f"String session verified - {me.first_name} (ID: {me.id})")
                if cfg["phone"]:
                    _ok(f"Phone: {cfg['phone']}")
                # Save user_id to account.json for per-account notifier
                cfg.setdefault("two_fa", {})["user_id"] = me.id
            except TimeoutError:
                _warn("Session authorized but couldn't fetch user info (timed out).")
            except Exception as exc:
                _warn(f"Session authorized but couldn't fetch user info: {exc}")

        except tl_errors.AuthKeyError:
            _err("This string session's auth key is invalid.")
            return
        except TimeoutError:
            _err(f"Connection timed out after {_CONNECT_TIMEOUT}s.")
            return
        except Exception as exc:
            _err(f"Verification failed: {exc}")
            return
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass

        if not _write_cfg(account_dir, cfg):
            return

        print()
        _sep("=")
        print(f"{C.GREEN}{C.BOLD}  Account #{index} added successfully (via string session)!{C.RESET}")
        _sep("=")
        print(f"  [DIR]  Path : accounts/{index}/")
        if cfg.get("phone"):
            print(f"  [PHN]  Phone: {cfg['phone']}")
        if cfg.get("label"):
            print(f"  [LBL]   Label: {cfg['label']}")
        print(f"  {C.DIM}No local session file needed - this account connects directly")
        print(f"  from the session_string stored in sessions.json.{C.RESET}")
        print()

        # v3.2.15+: Mandatory session rotation setup for string session import too
        print(f"  {C.CYAN}Setting up session rotation (mandatory)...{C.RESET}")
        await _setup_rotation_for_account(index, account_dir, session_string=session_string)

    except (KeyboardInterrupt, EOFError):
        print()
        _warn("Add via string session cancelled.")
    finally:
        # Same guarantee as the full-login flow: never leave an empty
        # accounts/N/ folder behind after a cancelled/failed attempt.
        _cleanup_if_empty(account_dir)


async def _ensure_sessions_json_for_all() -> None:
    """Ensure sessions.json exists for all accounts before any operation."""
    from Userbot.core.session_store import SessionStore, SessionsDoc, BreakerState
    dirs = _all_account_dirs()
    for d in dirs:
        try:
            # Try to get active session from sessions.json first
            from Userbot.core.session_store import SessionStore
            import re
            match = re.search(r'[/\\]accounts[/\\](\d+)', str(d))
            active_string = ""
            if match:
                idx = int(match.group(1))
                store = SessionStore(d, idx)
                doc = await store.load()
                if doc and doc.active and doc.active.string:
                    active_string = doc.active.string
            # Fallback: check for file-based session
            if not active_string:
                cfg = _read_cfg(d)
                if cfg and _has_file_session(d):
                    from telethon.sessions import StringSession
                    from telethon import TelegramClient
                    client = TelegramClient(str(d / "session"), cfg["api_id"], cfg["api_hash"])
                    active_string = StringSession.save(client.session)

            # Use the same store instance to avoid creating new locks
            store = SessionStore(d, int(d.name))
            # ensure_exists() already calls load() internally - don't call load() again!
            await store.ensure_exists(active_string)
        except Exception as exc:
            # Don't fail completely - create empty sessions.json and let rotation populate it later
            from datetime import datetime, timezone
            try:
                store = SessionStore(d, int(d.name))
                empty_doc = SessionsDoc(
                    schema=1,
                    active=None,
                    standby=None,
                    rotation_count=0,
                    last_rotation=None,
                    breaker=BreakerState(),
                )
                await store._atomic_write(empty_doc)
                _warn(f"Created empty sessions.json for account {d.name} (connection failed: {exc})")
            except Exception as exc2:
                _warn(f"Could not ensure sessions.json for account {d.name}: {exc2}")


async def _action_relogin() -> None:
    """Option 2: Re-create session for an existing account."""
    _print_header("Re-login Account")

    # Ensure sessions.json exists for all accounts first
    await _ensure_sessions_json_for_all()

    dirs = await _list_accounts(verbose=True)
    if not dirs:
        return

    raw = _ask("Account number to re-login")
    if not raw.isdigit():
        _err("Invalid account number.")
        return

    idx = int(raw)
    account_dir = ACCOUNTS_DIR / str(idx)
    cfg = _read_cfg(account_dir)
    if cfg is None:
        _err(f"accounts/{idx}/account.json not found or unreadable.")
        return

    label_or_phone = cfg.get("label") or cfg.get("phone", "?")
    print()
    _warn(f"You are about to re-login account #{idx} ({label_or_phone}).")

    # Choose relogin method
    print(f"  {C.BOLD}Relogin method:{C.RESET}")
    print(f"    {C.WHITE}1{C.RESET}  Full relogin - use current session to get login code from Telegram (42777), then create new session and replace")
    print(f"    {C.WHITE}2{C.RESET}  Standard relogin - request new code via phone (standard flow)")
    print(f"    {C.WHITE}3{C.RESET}  Cancel")
    print()

    choice = _ask("Choice", default="1")
    print()

    if choice == "3":
        _info("Re-login cancelled.")
        return

    if choice == "1":
        # Full relogin using current session to fetch code from 42777
        await _action_relogin_full(idx, account_dir, cfg)
    elif choice == "2":
        # Standard relogin
        await _action_relogin_standard(idx, account_dir, cfg)
    else:
        _err(f"Unknown choice: '{choice}'.")


async def _action_relogin_full(idx: int, account_dir: Path, cfg: dict) -> None:
    """Full relogin: create a temp client to request code, read code from active session, create new session."""
    label_or_phone = cfg.get("label") or cfg.get("phone", "?")

    _info("This will create a temporary client to request the login code from Telegram,")
    _info("read the code from your active session (42777/777000),")
    _info("then create a brand new session and replace the old one (no manual code entry needed).")
    # Check if we have an active session in sessions.json
    session_string = await _get_session_string(account_dir)
    if not session_string:
        _err("No active session found. Falling back to standard relogin.")
        await _action_relogin_standard(idx, account_dir, cfg)
        return
    if not _confirm("Continue?", default=True):
        _info("Re-login cancelled.")
        return

    from telethon import TelegramClient
    from telethon.sessions import StringSession
    from telethon import errors as tl_errors
    from telethon.tl.functions.auth import SendCodeRequest
    from telethon.tl.types import CodeSettings, InputPeerUser
    import re
    import time

    # Get 2FA password from account.json (plaintext storage for automation)
    two_fa_password = ""
    if cfg.get("two_fa", {}).get("password"):
        two_fa_password = cfg["two_fa"]["password"]
        _ok("2FA password found in account.json - automated login enabled.")
    else:
        _warn("No 2FA password configured in account.json - automated login may fail if 2FA required.")

    # Build the ACTIVE client to read code from (keep it connected)
    active_client = _build_client(cfg, account_dir, idx)

    try:
        await asyncio.wait_for(active_client.connect(), timeout=_CONNECT_TIMEOUT)

        # Check if active session is authorized
        authorized = await asyncio.wait_for(active_client.is_user_authorized(), timeout=_GET_ME_TIMEOUT)
        if not authorized:
            _err("Active session is not authorized. Falling back to standard relogin.")
            await active_client.disconnect()
            await _action_relogin_standard(idx, account_dir, cfg)
            return

        # Get current user info
        me = await asyncio.wait_for(active_client.get_me(), timeout=_GET_ME_TIMEOUT)
        _ok(f"Active session verified - {me.first_name} (ID: {me.id})")

        # Create a SEPARATE temp client WITH NO SESSION to send the code request
        # (doesn't invalidate active session because it has a different auth key)
        _info("Requesting login code via temporary client (no session)...")
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        from telethon.network.connection import ConnectionTcpAbridged
        from Userbot.config.loader import load_connection_settings
        from Userbot.config.models import Paths
        from Userbot.core.connection_selector import connection_mode_kwargs

        conn = load_connection_settings(Paths.from_base(BASE_DIR))
        kwargs = {"connection": ConnectionTcpAbridged}
        kwargs.update(connection_mode_kwargs(conn, default_connection=ConnectionTcpAbridged))

        temp_client = TelegramClient(
            StringSession(),  # Empty session - no auth key
            cfg["api_id"],
            cfg["api_hash"],
            **kwargs,
        )

        try:
            await asyncio.wait_for(temp_client.connect(), timeout=_CONNECT_TIMEOUT)

            # Send code request from temp client (this triggers Telegram to send code)
            sent_code = await asyncio.wait_for(
                temp_client(SendCodeRequest(
                    phone_number=cfg["phone"],
                    api_id=cfg["api_id"],
                    api_hash=cfg["api_hash"],
                    settings=CodeSettings(allow_flashcall=False, current_number=False),
                )),
                timeout=30.0,
            )

            phone_code_hash = sent_code.phone_code_hash

            # Debug: log the SentCodeType
            from telethon.tl.types.auth import SentCodeTypeApp, SentCodeTypeSms, SentCodeTypeFlashCall
            if isinstance(sent_code.type, SentCodeTypeApp):
                _info("Code sent via Telegram App (checking 777000)")
            elif isinstance(sent_code.type, SentCodeTypeSms):
                _info("Code sent via SMS")
            elif isinstance(sent_code.type, SentCodeTypeFlashCall):
                _info("Code sent via Flash Call")
            else:
                _info(f"Code sent via: {type(sent_code.type).__name__}")

        finally:
            # Temp client no longer needed for code request
            try:
                await temp_client.disconnect()
            except Exception:
                pass

        # NOW fetch the code from the ACTIVE session (which stayed connected)
        # Check both 42777 (regional) and 777000 (global official)
        # Resolve service account peers to get correct access_hash
        code = None
        code_pattern = re.compile(r'\b(\d{5})\b')
        sender_peers = []
        for user_id in (42777, 777000):
            try:
                entity = await active_client.get_entity(user_id)
                sender_peers.append(entity)
            except Exception:
                pass

        if not sender_peers:
            _err("Could not resolve service accounts for code retrieval.")
            _info("Falling back to standard relogin...")
            await active_client.disconnect()
            await _action_relogin_standard(idx, account_dir, cfg)
            return

        start_time = time.time()
        timeout = 60.0  # 60 seconds to retrieve code

        _info("Retrieving code from active session...")
        while time.time() - start_time < timeout:
            for peer in sender_peers:
                try:
                    messages = await active_client.get_messages(peer, limit=10)
                    for msg in messages:
                        if hasattr(msg, 'message') and msg.message:
                            match = code_pattern.search(msg.message)
                            if match:
                                code = match.group(1)
                                peer_id = peer.user_id if hasattr(peer, 'user_id') else peer
                                _ok(f"Code retrieved automatically from {peer_id}: {code}")
                                break
                except Exception:
                    continue
            if code:
                break
            await asyncio.sleep(1)

        if not code:
            _err("Could not retrieve code automatically from active session.")
            _info("Falling back to standard relogin...")
            await active_client.disconnect()
            await _action_relogin_standard(idx, account_dir, cfg)
            return

        # Create NEW session with the retrieved code (using phone_code_hash from temp client)
        # The phone_code_hash is valid across different clients - it's tied to the code sent by Telegram
        _info("Creating new session with retrieved code...")

        new_client = _build_client(cfg, account_dir, idx)

        try:
            await asyncio.wait_for(new_client.connect(), timeout=_CONNECT_TIMEOUT)

            # Sign in with the auto-retrieved code using the phone_code_hash
            try:
                await asyncio.wait_for(
                    new_client.sign_in(
                        phone=cfg["phone"],
                        code=code,
                        phone_code_hash=phone_code_hash,
                    ),
                    timeout=30.0,
                )
            except tl_errors.SessionPasswordNeededError:
                if two_fa_password:
                    _info("2FA required, using decrypted password...")
                    await asyncio.wait_for(
                        new_client.sign_in(password=two_fa_password),
                        timeout=30.0,
                    )
                else:
                    _err("2FA required but no password available. Falling back to manual.")
                    await new_client.disconnect()
                    await _action_relogin_standard(idx, account_dir, cfg)
                    return

            # Get the new string session
            new_session_string = StringSession.save(new_client.session)
            _ok("New session created successfully")

            # Verify and get user info
            me = await asyncio.wait_for(new_client.get_me(), timeout=_GET_ME_TIMEOUT)
            _ok(f"Login successful - {me.first_name} (ID: {me.id})")
            # Save user_id to account.json for per-account notifier
            cfg.setdefault("two_fa", {})["user_id"] = me.id
            if not _write_cfg(account_dir, cfg):
                _warn("Failed to save user_id to account.json")

            # NOW logout the old active session (after new one is verified working)
            _info("Logging out old session...")
            await active_client.log_out()

        finally:
            if new_client.is_connected():
                await new_client.disconnect()

        # Clear old session files
        await active_client.disconnect()
        sess_files = _session_files(account_dir)
        for p in sess_files:
            try:
                p.unlink()
                _info(f"Deleted: {p.name}")
            except Exception:
                pass

        # Setup rotation (mandatory) - this saves to sessions.json AND creates NEW standby
        print(f"  {C.CYAN}Setting up session rotation (mandatory)...{C.RESET}")
        await _setup_rotation_for_account(idx, account_dir, session_string=new_session_string)

    except Exception as exc:
        _err(f"Full relogin failed: {exc}")
        try:
            await active_client.disconnect()
        except Exception:
            pass
        # Fallback to standard
        _info("Falling back to standard relogin...")
        await _action_relogin_standard(idx, account_dir, cfg)


async def _action_relogin_standard(idx: int, account_dir: Path, cfg: dict) -> None:
    """Standard relogin: request new code via phone with automated 2FA from account.json."""
    from Userbot.core.session_store import SessionStore

    label_or_phone = cfg.get("label") or cfg.get("phone", "?")

    _info("This will delete the current session and request a new code via phone.")
    # Check if we have a session in sessions.json
    session_string = await _get_session_string(account_dir)
    if session_string:
        _info(
            "The stored session will also be cleared and replaced "
            "with a fresh one from the new login, so this always forces a "
            "brand-new auth key instead of silently reusing the old one."
        )
    if not _confirm("Continue?", default=True):
        _info("Re-login cancelled.")
        return

    # Get 2FA password from account.json (plaintext storage for automation)
    two_fa_password = ""
    if cfg.get("two_fa", {}).get("password"):
        two_fa_password = cfg["two_fa"]["password"]
        _ok("2FA password found in account.json - automated login enabled.")
    else:
        _warn("No 2FA password configured in account.json - will prompt if 2FA required.")

    # session_string is no longer stored in account.json - sessions.json is the single source of truth
    # _build_client() now reads from sessions.json only

    sess_files = _session_files(account_dir)
    for p in sess_files:
        try:
            p.unlink()
            _info(f"Deleted: {p.name}")
        except PermissionError:
            _err(
                f"Could not delete {p.name} — file is locked. "
                "Make sure main.py is not running for this account."
            )
            return
        except OSError as exc:
            _err(f"Could not delete {p.name}: {exc}")
            return

    # Need a custom login flow that uses the stored 2FA password
    # _login_with_2fa now clears the active session from sessions.json automatically
    success = await _login_with_2fa(idx, cfg, account_dir, two_fa_password)
    if success:
        _ok(f"Account #{idx} session recreated successfully.")
        # v3.2.15+: Mandatory rotation setup after re-login (in case vault was reset)
        print(f"  {C.CYAN}Setting up session rotation (mandatory)...{C.RESET}")
        # Pass session_string so it's saved to sessions.json before rotation setup
        session_string = await _get_session_string(account_dir)
        await _setup_rotation_for_account(idx, account_dir, session_string=session_string)


async def _action_edit() -> None:
    """Option 3: Edit existing account details."""
    # Ensure sessions.json exists for all accounts first
    await _ensure_sessions_json_for_all()

    _print_header("Edit Account")
    dirs = await _list_accounts(verbose=True)
    if not dirs:
        return

    raw = _ask("Account number to edit")
    if not raw.isdigit():
        _err("Invalid account number.")
        return

    idx = int(raw)
    account_dir = ACCOUNTS_DIR / str(idx)
    cfg = _read_cfg(account_dir)
    if cfg is None:
        _err(f"accounts/{idx}/account.json not found or unreadable.")
        return

    # Show current config summary
    print()
    _info("Current configuration:")
    print(f"    api_id   : {cfg.get('api_id', 'N/A')}")
    print(f"    api_hash : {str(cfg.get('api_hash', ''))[:6]}…")
    print(f"    phone    : {cfg.get('phone', 'N/A')}")
    print(f"    label    : {cfg.get('label') or f'{C.DIM}(not set){C.RESET}'}")
    sess_tag, _has_any = await _session_status(account_dir, cfg)
    print(f"    session  : {sess_tag}")
    print()

    # Ask user which field to edit
    print(f"  {C.BOLD}What to edit?{C.RESET}")
    print(f"    {C.WHITE}1{C.RESET}  All fields (full re-entry)")
    print(f"    {C.WHITE}2{C.RESET}  Label only (quick rename)")
    print(f"    {C.WHITE}3{C.RESET}  2FA password (view/update for rotation)")
    print(f"    {C.WHITE}4{C.RESET}  Cancel")
    print()

    try:
        choice = _ask("Choice", default="4")
    except (KeyboardInterrupt, EOFError):
        _info("Edit cancelled.")
        return

    if choice == "4":
        _info("Edit cancelled.")
        return

    if choice == "3":
        # Option 3: 2FA password for rotation (stored directly in account.json as plaintext)
        current_password = cfg.get("two_fa", {}).get("password", "")

        if current_password:
            print()
            _ok(f"Current 2FA password: {current_password}")
        else:
            print()
            _warn("No 2FA password configured yet.")
            _info("Enter a 2FA password to enable automated standby creation.")

        if _confirm("Set or update 2FA password?", default=not current_password):
            while True:
                password = _ask("Enter 2FA password (from Telegram)", secret=True)
                if not password:
                    _err("Password cannot be empty.")
                    continue
                password2 = _ask("Confirm 2FA password", secret=True)
                if password != password2:
                    _err("Passwords do not match.")
                    continue
                break

            # Save directly to account.json (plaintext for automation)
            cfg["two_fa"] = {"password": password}
            if _write_cfg(account_dir, cfg):
                _ok("2FA password stored in account.json for automated standby creation.")
            else:
                _err("Failed to save 2FA password to account.json.")
        return

    if choice == "2":
        # Quick label-only edit
        print()
        _info(f"Current label: {cfg.get('label') or '(not set)'}")
        _info("Press Enter without typing to remove the label.")
        raw_label = _ask("New label", default=cfg.get("label", ""))
        new_label = _validate_label(raw_label)

        if new_label == cfg.get("label", ""):
            _info("Label unchanged.")
            return

        backup = _backup_cfg(account_dir)
        if backup:
            _info(f"Backup created: {backup.name}")

        cfg["label"] = new_label
        if _write_cfg(account_dir, cfg):
            if new_label:
                _ok(f"Label updated to: {new_label}")
            else:
                _ok("Label removed.")
        return

    if choice == "1":
        # Full re-entry — read-modify-write preserving ALL fields
        # (not just the ones the CLI knows about). This ensures future
        # extensions don't lose data when the user edits basic fields.
        print()
        _info("Current values will be shown as defaults. Press Enter to keep them.")
        print()

        new_known = _collect_info(idx, existing=cfg)
        if new_known is None:
            return

        # Check if anything actually changed among known fields
        known_keys = ("api_id", "api_hash", "phone", "label")
        if all(new_known.get(k) == cfg.get(k) for k in known_keys):
            _info("No changes detected.")
            return

        # Warn if credentials changed (session will need re-login)
        credentials_changed = (
            new_known["api_id"] != cfg.get("api_id")
            or new_known["api_hash"] != cfg.get("api_hash")
        )

        # Start with a COPY of the full existing config (preserves unknown fields)
        new_cfg = dict(cfg)

        # Update only the known fields from the collected input
        for k in known_keys:
            new_cfg[k] = new_known[k]

        if credentials_changed:
            _warn(
                "Changing api_id or api_hash will invalidate the existing session. "
                "You will need to re-login (option 2) afterwards."
            )
            # session_string is no longer stored in account.json - sessions.json is the single source of truth
        # Credentials unchanged: existing session in sessions.json remains valid

        backup = _backup_cfg(account_dir)
        if backup:
            _info(f"Backup created: {backup.name}")

        if _write_cfg(account_dir, new_cfg):
            _ok(f"Account #{idx} updated.")
            if new_cfg.get("label"):
                _ok(f"Label: {new_cfg['label']}")
            if credentials_changed:
                _info("Run option 2 (re-login) to create a new session.")
        return

    _err(f"Unknown choice: '{choice}'.")


async def _action_remove() -> None:
    """Option 4: Permanently remove an account folder."""
    _print_header("Remove Account")
    dirs = await _list_accounts(verbose=True)
    if not dirs:
        return

    raw = _ask("Account number to remove")
    if not raw.isdigit():
        _err("Invalid account number.")
        return

    idx = int(raw)
    account_dir = ACCOUNTS_DIR / str(idx)
    if not account_dir.exists():
        _err(f"accounts/{idx}/ does not exist.")
        return

    cfg = _read_cfg(account_dir)
    label_or_phone = (cfg.get("label") or cfg.get("phone", "unknown")) if cfg else "unknown"
    print()
    _warn(f"You are about to PERMANENTLY delete account #{idx} ({label_or_phone}).")
    _warn("This will remove the session file, settings, and all account data.")
    print()

    confirm_text = _ask(f"Type the account number '{idx}' to confirm")
    if confirm_text != str(idx):
        _info("Removal cancelled.")
        return

    try:
        shutil.rmtree(account_dir)
        _ok(f"Account #{idx} removed.")
    except PermissionError:
        _err(
            "Could not remove folder — some files are locked. "
            "Make sure main.py is not running for this account."
        )
    except OSError as exc:
        _err(f"Failed to remove accounts/{idx}/: {exc}")


async def _action_list() -> None:
    """Option 5: Display all accounts."""
    _print_header("All Accounts")
    await _list_accounts(verbose=True)


async def _action_force_failover(idx: int, account_dir: Path, cfg: dict, doc) -> None:
    """Force failover to standby session when active failed but standby is healthy."""
    _print_header(f"Force Failover - Account #{idx}")

    label_or_phone = cfg.get("label") or cfg.get("phone", "?")
    _warn(f"Initiating failover for account #{idx} ({label_or_phone})...")
    print()

    try:
        from Userbot.core.session_store import SessionStore
        store = SessionStore(account_dir, idx)

        # Swap roles: standby becomes active
        new_doc = await store.swap_roles(reason="MANUAL_FAILOVER")
        _ok(f"Failover complete! Standby promoted to active (slot: {new_doc.active.slot})")

        # Update AccountClient if we can access it (not available in CLI context)
        # The running bot will pick up the new active session on next rotation check
        _info("The running bot will detect the new active session automatically.")
        _info("If bot is not running, restart it to use the new active session.")

        # Schedule new standby creation
        _info("Scheduling new standby session creation...")
        try:
            from Userbot.core.session_rotator import SessionRotator, SessionRotatorConfig
            from Userbot.core.creation_breaker import CreationBreaker
            from Userbot.core.notifier import Notifier
            from Userbot.core.health_monitor import HealthMonitor
            from Userbot.config.loader import load_connection_settings
            from Userbot.config.models import Paths, AccountConfig, TwoFaConfig
            from Userbot.core.telegram_client import AccountClient

            # Build minimal AccountConfig for rotator
            session_string = new_doc.active.string
            two_fa_cfg = TwoFaConfig()
            if cfg.get("two_fa"):
                two_fa_cfg = TwoFaConfig(password=cfg["two_fa"].get("password", ""))

            acc_cfg = AccountConfig(
                index=idx,
                account_dir=account_dir,
                session_path=str(account_dir / "session"),
                api_id=cfg["api_id"],
                api_hash=cfg["api_hash"],
                phone=cfg.get("phone", ""),
                log_file=str(account_dir / "account.log"),
                settings_dir=Paths.from_base(BASE_DIR).settings / str(idx),
                session_string=session_string,
                two_fa=two_fa_cfg,
            )

            session_store = SessionStore(account_dir, idx)
            rot_config = SessionRotatorConfig()
            breaker = CreationBreaker()
            notifier = Notifier()
            health_monitor = HealthMonitor(account_dir, idx, session_store)
            conn_settings = load_connection_settings(Paths.from_base(BASE_DIR))
            ac = AccountClient(acc_cfg, conn_settings)

            session_rotator = SessionRotator(
                cfg=acc_cfg,
                store=session_store,
                ac=ac,
                breaker=breaker,
                notifier=notifier,
                rotation_config=rot_config,
                health_monitor=health_monitor,
                reconnector=None,
            )

            # Fire-and-forget background standby creation
            asyncio.create_task(session_rotator._create_standby_background())
            await health_monitor.update()
            _ok("New standby creation scheduled in background.")
        except Exception as exc:
            _warn(f"Standby creation will happen on bot startup: {exc}")

    except Exception as exc:
        _err(f"Failover failed: {exc}")
        _info("Try re-login (option 2) as fallback.")


async def _action_verify() -> None:
    """Option 6: Verify if active and standby sessions are valid by actually connecting to Telegram."""
    _print_header("Verify Session")
    dirs = await _list_accounts(verbose=True)
    if not dirs:
        return

    raw = _ask("Account number to verify")
    if not raw.isdigit():
        _err("Invalid account number.")
        return

    idx = int(raw)
    account_dir = ACCOUNTS_DIR / str(idx)
    cfg = _read_cfg(account_dir)
    if cfg is None:
        _err(f"accounts/{idx}/account.json not found or unreadable.")
        return

    # Check if we have any session
    if not _has_file_session(account_dir) and not await _has_string_session(account_dir):
        _err(f"No session (file or string) found for account #{idx}. Use option 2 to login.")
        return

    try:
        from telethon import errors as tl_errors
    except ImportError:
        _err("telethon is not installed. Run: pip install telethon")
        return

    label_or_phone = cfg.get("label") or cfg.get("phone", "?")

    # Load sessions.json to check both active and standby
    from Userbot.core.session_store import SessionStore
    store = SessionStore(account_dir, idx)
    doc = await store.load()

    _info(f"Verifying sessions for account #{idx} ({label_or_phone})...")

    # Check active session
    active_valid = False
    active_error = None
    active_info = None

    # Try sessions.json active session first
    has_active_string = doc and doc.active and doc.active.string

    if has_active_string:
        _info("Checking active session (from sessions.json)...")
        is_valid, error = await _verify_session_with_telegram(cfg, account_dir, idx)
        if is_valid:
            active_valid = True
            # Get additional info
            client = _build_client(cfg, account_dir, idx)
            try:
                await asyncio.wait_for(client.connect(), timeout=_CONNECT_TIMEOUT)
                me = await asyncio.wait_for(client.get_me(), timeout=_GET_ME_TIMEOUT)
                active_info = f"{me.first_name} (ID: {me.id})"
                if me.username:
                    active_info += f", @{me.username}"
            except Exception:
                active_info = "verified (no user info)"
            finally:
                try:
                    await client.disconnect()
                except Exception:
                    pass
        else:
            active_error = error
    else:
        _warn("No active session found in sessions.json")
        # Fallback: check file-based session
        if _has_file_session(account_dir):
            _info("Checking active session (from file-based session)...")
            is_valid, error = await _verify_session_with_telegram(cfg, account_dir, idx)
            if is_valid:
                active_valid = True
                client = _build_client(cfg, account_dir, idx)
                try:
                    await asyncio.wait_for(client.connect(), timeout=_CONNECT_TIMEOUT)
                    me = await asyncio.wait_for(client.get_me(), timeout=_GET_ME_TIMEOUT)
                    active_info = f"{me.first_name} (ID: {me.id})"
                    if me.username:
                        active_info += f", @{me.username}"
                except Exception:
                    active_info = "verified (no user info)"
                finally:
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
            else:
                active_error = error

    # Check standby session
    standby_valid = False
    standby_error = None
    standby_info = None

    if doc and doc.standby and doc.standby.string:
        _info("Checking standby session...")
        # Build a config with the standby session string for verification
        standby_cfg = dict(cfg)
        # We need to temporarily build a client with the standby session string
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        from telethon.network.connection import ConnectionTcpAbridged
        from Userbot.config.loader import load_connection_settings
        from Userbot.config.models import Paths
        from Userbot.core.connection_selector import connection_mode_kwargs

        # Build client with standby session string
        session = StringSession(doc.standby.string)
        conn = load_connection_settings(Paths.from_base(BASE_DIR))
        kwargs = {"connection": ConnectionTcpAbridged}
        kwargs.update(connection_mode_kwargs(conn, default_connection=ConnectionTcpAbridged))

        standby_client = TelegramClient(session, cfg["api_id"], cfg["api_hash"], **kwargs)
        try:
            await asyncio.wait_for(standby_client.connect(), timeout=_CONNECT_TIMEOUT)
            authorized = await asyncio.wait_for(standby_client.is_user_authorized(), timeout=_GET_ME_TIMEOUT)
            if authorized:
                me = await asyncio.wait_for(standby_client.get_me(), timeout=_GET_ME_TIMEOUT)
                standby_valid = True
                standby_info = f"{me.first_name} (ID: {me.id})"
                if me.username:
                    standby_info += f", @{me.username}"
            else:
                standby_error = "Not authorized"
        except tl_errors.AuthKeyError as exc:
            standby_error = f"Auth key error: {exc}"
        except TimeoutError:
            standby_error = "Timeout"
        except Exception as exc:
            standby_error = str(exc)
        finally:
            try:
                await standby_client.disconnect()
            except Exception:
                pass
    else:
        _warn("No standby session found in sessions.json (standby not created yet)")

    # Report results
    print()
    _sep("=")
    print(f"{C.BOLD}Verification Results for Account #{idx}:{C.RESET}")
    _sep("=")

    # Active session report
    if active_valid:
        _ok(f"ACTIVE: {active_info}")
        if doc and doc.active:
            _info(f"  Created: {doc.active.created_at}, Status: {doc.active.status}")
    else:
        _err(f"ACTIVE: Failed - {active_error or 'No active session'}")

    # Standby session report
    if standby_valid:
        _ok(f"STANDBY: {standby_info}")
        if doc and doc.standby:
            _info(f"  Created: {doc.standby.created_at}, Status: {doc.standby.status}")
            if doc.standby.last_probe_ok:
                _info(f"  Last probe: {doc.standby.last_probe_ok}")
    elif doc and doc.standby and doc.standby.string:
        _err(f"STANDBY: Failed - {standby_error or 'Verification failed'}")
        if doc.standby.status:
            _info(f"  Status in sessions.json: {doc.standby.status}")
    else:
        _warn("STANDBY: Not created yet (run re-login option 2 to create)")

    _sep("=")

    # Summary with actionable guidance
    if active_valid and standby_valid:
        _ok("Both active and standby sessions are healthy!")
    elif active_valid and not (doc and doc.standby and doc.standby.string):
        _ok("Active session is healthy. Standby will be created automatically on next startup or via re-login.")
    elif not active_valid and standby_valid:
        _err("ACTIVE: FAILED → STANDBY: HEALTHY")
        _warn("Action required: Failover to standby session NOW")
        print()
        print(f"  {C.YELLOW}{C.BOLD}Options:{C.RESET}")
        print(f"    {C.WHITE}7{C.RESET}  Force failover to standby NOW (recommended)")
        print(f"    {C.WHITE}2{C.RESET}  Re-login (creates new session, loses standby)")
        print(f"    {C.WHITE}Enter{C.RESET}  Return to main menu")
        print()
        try:
            action = _ask("Action", default="7")
            if action == "7":
                await _action_force_failover(idx, account_dir, cfg, doc)
                return
        except (KeyboardInterrupt, EOFError):
            pass
    elif not active_valid:
        _err("Active session is invalid! Use option 2 (Re-login) to fix.")
    else:
        _warn("Active session is healthy but standby has issues. Consider re-login to recreate both.")


# -- Main Menu -----------------------------------------------------------------

async def _main() -> None:
    _print_header(f"Multi-Account Userbot - Account Manager (v{__version__}+)")

    while True:
        print(f"  {C.BOLD}Options:{C.RESET}")
        print(f"    {C.WHITE}1{C.RESET}  Add new account (full login or string session)")
        print(f"    {C.WHITE}2{C.RESET}  Re-login / recreate session")
        print(f"    {C.WHITE}3{C.RESET}  Edit account details (incl. label, 2FA)")
        print(f"    {C.WHITE}4{C.RESET}  Remove account")
        print(f"    {C.WHITE}5{C.RESET}  List accounts")
        print(f"    {C.WHITE}6{C.RESET}  Verify session")
        print(f"    {C.WHITE}7{C.RESET}  Exit")
        print()

        try:
            choice = _ask_choice()
        except (KeyboardInterrupt, EOFError):
            print()
            _info("Goodbye.")
            break

        print()

        try:
            if choice == "1":
                await _action_add()
            elif choice == "2":
                await _action_relogin()
            elif choice == "3":
                await _action_edit()
            elif choice == "4":
                await _action_remove()
            elif choice == "5":
                await _action_list()
            elif choice == "6":
                await _action_verify()
            elif choice in ("7", "q", "Q"):
                _info("Goodbye.")
                break
            else:
                _err(f"Unknown option: '{choice}' - enter 1 to 7.")
        except (KeyboardInterrupt, EOFError):
            print()
            _warn("Operation cancelled.")

        # Always return to main menu (no confirmation prompt like settings_menu)


def main() -> None:
    # Windows consoles and redirected pipes can default to legacy
    # single-byte code pages (cp1252/437), where the box-drawing
    # characters in the menu output raise UnicodeEncodeError. Force
    # UTF-8 on the three text streams so the output never depends on
    # the host console's code page.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except (AttributeError, ValueError, OSError):
            pass

    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        print(f"\n{C.YELLOW}  Interrupted.{C.RESET}\n")
        sys.exit(0)


if __name__ == "__main__":
    main()