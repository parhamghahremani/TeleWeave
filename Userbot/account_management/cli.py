#!/usr/bin/env python3
"""TeleWeave Account Manager CLI.

This file replaces Userbot/account_management/cli.py.

Safety goals
------------
* Never create a second live TelegramClient for an authorization key already
  owned by the main TeleWeave process in this installation.
* Never destroy the current active session before a replacement authorization
  has been created, verified, and durably persisted.
* Never infer the session source. Every client is built with an explicit
  StringSession or file-session path.
* Never replace an unreadable sessions.json with an empty document.
* Treat Active and Standby as separate authorizations, not two copies of one
  serialized session.

Compatibility
-------------
* Keeps the existing seven-option interactive menu.
* Keeps account.json and sessions.json as the existing storage formats.
* Uses the project's public SessionStore methods (load, set_active,
  swap_roles) and the system-wide connection selector.
* Acquires the same data/teleweave.lock file as the main application.
* Session Rotation remains owned by the main application's startup lifecycle.
  The CLI persists the active session and deliberately does not launch an
  unsupervised background standby-creation task.

2FA storage
-----------
Reusable 2FA passwords are stored directly in account.json as plaintext
for automated standby creation. The CLI masks input and asks for confirmation.
"""
from __future__ import annotations

import atexit
import asyncio
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
import re
import shutil
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from Userbot import __version__
from Userbot.core.connection_manager import (
    get_connection_manager,
    fingerprint_from_string_session,
    compute_auth_key_fingerprint,
    ConnectionState,
)
from Userbot.config.loader import load_connection_settings
from Userbot.config.models import Paths, AccountConfig, ConnectionSettings, TwoFaConfig, RotationSettings

# ---------------------------------------------------------------------------
# Paths and environment
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent.parent  # Userbot/
PROJECT_ROOT = BASE_DIR.parent
ACCOUNTS_DIR = BASE_DIR / "accounts"
DATA_DIR = BASE_DIR / "data"
LOG_DIR = DATA_DIR / "logs"
LOG_FILE = LOG_DIR / "account-manager.log"

_PHONE_E164_RE = re.compile(r"^\+[1-9][0-9]{6,14}$", re.ASCII)
_API_HASH_RE = re.compile(r"^[0-9a-fA-F]{32}$", re.ASCII)
_ASCII_DIGITS_RE = re.compile(r"^[0-9]+$", re.ASCII)
_API_ID_MIN = 1000
_API_ID_MAX = 99_999_999
_LABEL_MAX_LEN = 40
_MAX_RETRIES = 5
_CONNECT_TIMEOUT = 30.0
_CODE_REQUEST_TIMEOUT = 30.0
_SIGNIN_TIMEOUT = 30.0
_GET_ME_TIMEOUT = 10.0
_DISCONNECT_TIMEOUT = 8.0
_CODE_RETRIEVAL_TIMEOUT = 60.0
_MAX_FLOOD_WAIT = 300
_RECOVERY_KEEP = 3

_FA_AR_DIGITS = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
    "01234567890123456789",
)


class C:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    CYAN = "\033[96m"
    WHITE = "\033[97m"


class SessionStoreError(RuntimeError):
    """The account's session store is missing, unreadable, or inconsistent."""


class AccountBusyError(RuntimeError):
    """The main TeleWeave process or another account manager owns the lock."""


_LOGGER = logging.getLogger("teleweave.account_manager")
_PROCESS_LOCK_FD: int | None = None
_PROCESS_LOCK_PATH: Path | None = None


def _load_environment() -> None:
    """Load the project .env lazily, without importing optional Telegram code."""
    try:
        from Userbot.config.env import load_dotenv
        load_dotenv(PROJECT_ROOT / ".env")
    except ImportError:
        # The menu and non-network operations can still start without optional
        # runtime dependencies. Network operations report their own errors.
        pass


def _setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if _LOGGER.handlers:
        return
    handler = RotatingFileHandler(
        LOG_FILE,
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"
    ))
    _LOGGER.addHandler(handler)
    _LOGGER.setLevel(logging.INFO)
    _LOGGER.propagate = False


def _enable_windows_ansi() -> None:
    """Enable ANSI output without launching a shell process."""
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
        # Color codes are cosmetic; a console without ANSI support is usable.
        pass


def _acquire_process_lock() -> None:
    """Acquire the same OS-level lock used by Application.run().

    This is intentionally fail-closed. The CLI must not connect using an
    Active authorization while the main TeleWeave process owns the session.
    Unlike the application's legacy helper, this opens without O_TRUNC so a
    failed lock attempt cannot erase the current owner's PID diagnostics.
    """
    global _PROCESS_LOCK_FD, _PROCESS_LOCK_PATH

    lock_path = DATA_DIR / "teleweave.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(lock_path, flags, 0o600)

    try:
        if sys.platform == "win32":
            import msvcrt
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
                os.fsync(fd)
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                os.lseek(fd, 0, os.SEEK_SET)
                owner = os.read(fd, 128).decode("utf-8", "replace").strip()
                raise AccountBusyError(
                    f"Another TeleWeave process holds {lock_path} (owner: {owner or 'unknown'})."
                ) from exc
        else:
            import fcntl
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                os.lseek(fd, 0, os.SEEK_SET)
                owner = os.read(fd, 128).decode("utf-8", "replace").strip()
                raise AccountBusyError(
                    f"Another TeleWeave process holds {lock_path} (owner: {owner or 'unknown'})."
                ) from exc

        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        payload = f"{os.getpid()}\n{time.time():.0f}\n".encode("ascii")
        os.write(fd, payload)
        os.fsync(fd)
        _PROCESS_LOCK_FD = fd
        _PROCESS_LOCK_PATH = lock_path
        atexit.register(_release_process_lock)
        _LOGGER.info("Account Manager acquired process lock: %s", lock_path)
    except Exception:
        if _PROCESS_LOCK_FD != fd:
            try:
                os.close(fd)
            except OSError:
                pass
        raise


def _release_process_lock() -> None:
    global _PROCESS_LOCK_FD
    fd = _PROCESS_LOCK_FD
    if fd is None:
        return
    try:
        if sys.platform == "win32":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass
    _PROCESS_LOCK_FD = None


# ---------------------------------------------------------------------------
# Input, validation, and presentation
# ---------------------------------------------------------------------------


def _ok(message: str) -> None:
    print(f"{C.GREEN}  [OK]  {message}{C.RESET}")


def _err(message: str) -> None:
    print(f"{C.RED}  [ERR] {message}{C.RESET}")


def _info(message: str) -> None:
    print(f"{C.CYAN}  >>   {message}{C.RESET}")


def _warn(message: str) -> None:
    print(f"{C.YELLOW}  [!]  {message}{C.RESET}")


def _sep(char: str = "-", width: int = 70) -> None:
    print(f"{C.DIM}{char * width}{C.RESET}")


def _print_header(title: str) -> None:
    print()
    _sep("=")
    print(f"{C.BOLD}{C.CYAN}  {title}{C.RESET}")
    _sep("=")
    print()


def _ask(
    prompt: str,
    default: str = "",
    *,
    secret: bool = False,
    show_default: bool = True,
) -> str:
    """Read one value; secret prompts never reveal their default or input."""
    suffix = f" [{default}]" if default and show_default and not secret else ""
    display = f"{C.BOLD}  {prompt}{suffix}: {C.RESET}"
    if secret:
        import getpass
        value = getpass.getpass(display)
    else:
        value = input(display).strip()
    return value if value else default


async def _ask_async(
    prompt: str,
    default: str = "",
    *,
    secret: bool = False,
    show_default: bool = True,
) -> str:
    """Run blocking terminal input in a worker thread while asyncio is alive."""
    return await asyncio.to_thread(
        _ask,
        prompt,
        default,
        secret=secret,
        show_default=show_default,
    )


def _confirm(prompt: str, default: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    reply = _ask(
        f"{prompt} ({hint})",
        default="y" if default else "n",
        show_default=False,
    ).strip().lower()
    return reply in {"y", "yes", "1", "true"}


async def _confirm_async(prompt: str, default: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    reply = await _ask_async(
        f"{prompt} ({hint})",
        default="y" if default else "n",
        show_default=False,
    )
    return reply.strip().lower() in {"y", "yes", "1", "true"}


def _normalize_digits(value: str) -> str:
    return value.translate(_FA_AR_DIGITS)


def _is_ascii_digits(value: str) -> bool:
    return bool(value) and bool(_ASCII_DIGITS_RE.fullmatch(value))


def _validate_api_id(raw: str) -> int | None:
    value = _normalize_digits(raw.strip())
    if not _is_ascii_digits(value):
        return None
    try:
        number = int(value)
    except ValueError:
        return None
    return number if _API_ID_MIN <= number <= _API_ID_MAX else None


def _validate_api_hash(raw: str) -> str | None:
    value = raw.strip()
    return value if _API_HASH_RE.fullmatch(value) else None


def _normalize_phone(raw: str) -> str | None:
    value = _normalize_digits(raw.strip())
    value = re.sub(r"[\s\-()]", "", value)
    if value.startswith("00"):
        value = "+" + value[2:]
    elif not value.startswith("+"):
        value = "+" + value
    return value if _PHONE_E164_RE.fullmatch(value) else None


def _validate_label(raw: str) -> str:
    value = re.sub(r"[\x00-\x1f\x7f]", "", raw.strip())
    return value[:_LABEL_MAX_LEN]


def _parse_account_index(raw: str) -> int | None:
    value = _normalize_digits(raw.strip())
    if not _is_ascii_digits(value):
        return None
    try:
        index = int(value)
    except ValueError:
        return None
    return index if index > 0 else None


def _env_float(key: str, default: float, *, minimum: float = 0.1, maximum: float = 300.0) -> float:
    raw = os.environ.get(key, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
        if not math.isfinite(value) or not minimum <= value <= maximum:
            raise ValueError("out of range")
        return value
    except ValueError:
        _warn(f"Invalid {key}; using default {default}.")
        _LOGGER.warning("Invalid environment value for %s; default used", key)
        return default


def _env_int(key: str, default: int, *, minimum: int = 1, maximum: int = 10) -> int:
    raw = os.environ.get(key, "").strip()
    if not raw:
        return default
    try:
        value = int(_normalize_digits(raw))
        if not minimum <= value <= maximum:
            raise ValueError("out of range")
        return value
    except ValueError:
        _warn(f"Invalid {key}; using default {default}.")
        _LOGGER.warning("Invalid environment value for %s; default used", key)
        return default


def _load_timeouts() -> None:
    global _CONNECT_TIMEOUT, _CODE_REQUEST_TIMEOUT, _SIGNIN_TIMEOUT
    global _GET_ME_TIMEOUT, _DISCONNECT_TIMEOUT, _CODE_RETRIEVAL_TIMEOUT, _MAX_RETRIES
    _CONNECT_TIMEOUT = _env_float("LOGIN_CONNECT_TIMEOUT", 30.0)
    _CODE_REQUEST_TIMEOUT = _env_float("LOGIN_CODE_TIMEOUT", 30.0)
    _SIGNIN_TIMEOUT = _env_float("LOGIN_SIGNIN_TIMEOUT", 30.0)
    _GET_ME_TIMEOUT = _env_float("LOGIN_GET_ME_TIMEOUT", 10.0)
    _DISCONNECT_TIMEOUT = _env_float("LOGIN_DISCONNECT_TIMEOUT", 8.0)
    _CODE_RETRIEVAL_TIMEOUT = _env_float("LOGIN_CODE_RETRIEVAL_TIMEOUT", 60.0)
    _MAX_RETRIES = _env_int("LOGIN_MAX_RETRIES", 5, minimum=1, maximum=10)


def _make_account_config(index: int, cfg: dict[str, Any], account_dir: Path) -> AccountConfig:
    """Build a fully-populated AccountConfig for CLI operations.

    All required fields are derived from the account directory layout and
    account.json. This avoids duplicating the same path logic in 8 places.
    """
    session_path = str(account_dir / f"session{index}")
    log_file = str(LOG_DIR / f"account{index}.log")
    settings_dir = BASE_DIR / "data" / "settings" / f"account{index}"
    two_fa_dict = cfg.get("two_fa") or {}
    if isinstance(two_fa_dict, dict):
        two_fa = TwoFaConfig(
            password=two_fa_dict.get("password", ""),
            user_id=int(two_fa_dict.get("user_id", 0) or 0),
        )
    else:
        two_fa = TwoFaConfig()
    return AccountConfig(
        index=index,
        account_dir=account_dir,
        session_path=session_path,
        api_id=cfg["api_id"],
        api_hash=cfg["api_hash"],
        phone=cfg.get("phone", ""),
        log_file=log_file,
        settings_dir=settings_dir,
        session_string="",
        rotation=RotationSettings(),
        two_fa=two_fa,
    )


# ---------------------------------------------------------------------------
# Account files and safe persistence
# ---------------------------------------------------------------------------


def _all_account_dirs() -> list[Path]:
    ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        result = [
            item for item in ACCOUNTS_DIR.iterdir()
            if item.is_dir() and item.name.isascii() and item.name.isdigit()
        ]
    except OSError as exc:
        _err(f"Cannot list accounts directory: {exc}")
        return []
    return sorted(result, key=lambda item: int(item.name))


def _next_index() -> int:
    """Allocate a never-reused account index while the global process lock is held."""
    ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
    counter = ACCOUNTS_DIR / ".next_index"
    try:
        raw = counter.read_text(encoding="ascii").strip()
        candidate = int(raw) if raw.isascii() and raw.isdigit() else 0
    except (OSError, ValueError):
        candidate = 0
    if candidate <= 0:
        candidate = max((int(path.name) for path in _all_account_dirs()), default=0) + 1
    used_indices = {int(path.name) for path in _all_account_dirs()}
    trash_root = ACCOUNTS_DIR / ".trash"
    if trash_root.is_dir():
        for trashed in trash_root.iterdir():
            match = re.match(r"^account_([0-9]+)_", trashed.name)
            if match and match.group(1).isascii():
                used_indices.add(int(match.group(1)))
    candidate = max(candidate, max(used_indices, default=0) + 1)

    while True:
        folder = ACCOUNTS_DIR / str(candidate)
        try:
            folder.mkdir(exist_ok=False)
            break
        except FileExistsError:
            candidate += 1

    tmp = counter.with_name(f".next_index.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(f"{candidate + 1}\n", encoding="ascii")
        os.replace(tmp, counter)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        # The allocated directory itself prevents this index from being reused.
        _warn("Could not update account index counter; directory allocation is still reserved.")
    return candidate


def _read_cfg(folder: Path) -> dict[str, Any] | None:
    path = folder / "account.json"
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _warn(f"Cannot read {path}: {exc}")
        _LOGGER.warning("Cannot read account config for %s: %s", folder.name, type(exc).__name__)
        return None
    if not isinstance(value, dict):
        _warn(f"{path} must contain a JSON object; account skipped.")
        return None
    api_id = value.get("api_id")
    if (
        not isinstance(api_id, int)
        or isinstance(api_id, bool)
        or not (_API_ID_MIN <= api_id <= _API_ID_MAX)
    ):
        _warn(f"{path} has an invalid api_id; account skipped.")
        return None
    api_hash = value.get("api_hash")
    if not isinstance(api_hash, str) or not _API_HASH_RE.fullmatch(api_hash.strip()):
        _warn(f"{path} has an invalid api_hash; account skipped.")
        return None
    value["api_hash"] = api_hash.strip()
    phone = value.get("phone", "")
    if phone is not None and not isinstance(phone, str):
        _warn(f"{path} has an invalid phone field; account skipped.")
        return None
    value["phone"] = phone or ""
    label = value.get("label", "")
    if label is not None and not isinstance(label, str):
        _warn(f"{path} has an invalid label field; account skipped.")
        return None
    value["label"] = label or ""
    two_fa = value.get("two_fa", {})
    if two_fa is None:
        two_fa = {}
    elif not isinstance(two_fa, dict):
        _warn(f"{path} has invalid two_fa metadata; account skipped.")
        return None
    if two_fa.get("password") is not None and not isinstance(two_fa.get("password"), str):
        _warn(f"{path} has an invalid stored 2FA password field; account skipped.")
        return None
    if two_fa.get("user_id") is not None:
        user_id = two_fa["user_id"]
        if isinstance(user_id, bool) or not (isinstance(user_id, int) or (isinstance(user_id, str) and user_id.isascii() and user_id.isdigit())):
            _warn(f"{path} has an invalid Telegram user_id; account skipped.")
            return None
        two_fa["user_id"] = int(user_id)
    value["two_fa"] = two_fa
    return value


def _write_cfg(folder: Path, cfg: dict[str, Any]) -> bool:
    """Persist account.json using the project's atomic JSON writer."""
    filtered = {
        key: value for key, value in cfg.items()
        if key not in {"session_string", "rotation", "has_2fa"}
    }
    try:
        from Userbot.helpers.utils import write_json_file_atomic
        error = write_json_file_atomic(
            folder / "account.json",
            filtered,
            indent=2,
            tmp_suffix=".json.tmp",
        )
    except Exception as exc:
        _err(f"Could not write account.json ({type(exc).__name__}).")
        _LOGGER.exception("account.json write failed for account %s", folder.name)
        return False
    if error is not None:
        _err(f"Failed to write account.json: {error}")
        _LOGGER.error("Atomic account config write failed for account %s", folder.name)
        return False
    _restrict_file_permissions(folder / "account.json")
    return True


def _restrict_file_permissions(path: Path) -> None:
    """Best-effort Unix permissions; Windows ACLs remain controlled by the OS."""
    try:
        if path.is_dir():
            os.chmod(path, 0o700)
        elif path.exists():
            os.chmod(path, 0o600)
    except OSError:
        pass


def _backup_cfg(folder: Path) -> Path | None:
    """Create a timestamped metadata backup with reusable 2FA secrets redacted."""
    source = folder / "account.json"
    if not source.is_file():
        return None
    cfg = _read_cfg(folder)
    if cfg is None:
        return None
    safe_cfg = dict(cfg)
    two_fa = safe_cfg.get("two_fa")
    if isinstance(two_fa, dict) and two_fa.get("password"):
        safe_two_fa = dict(two_fa)
        safe_two_fa["password"] = "<REDACTED>"
        safe_cfg["two_fa"] = safe_two_fa
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    target = folder / f"account.json.redacted_backup_{stamp}"
    try:
        target.write_text(json.dumps(safe_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        shutil.copystat(source, target, follow_symlinks=True)
        _restrict_file_permissions(target)
        backups = sorted(
            folder.glob("account.json.redacted_backup_*"),
            key=lambda item: item.name,
            reverse=True,
        )
        for obsolete in backups[5:]:
            try:
                obsolete.unlink()
            except OSError:
                _LOGGER.warning("Could not prune old metadata backup %s", obsolete.name)
        return target
    except OSError as exc:
        _warn(f"Could not create redacted config backup: {exc}")
        return None


def _session_files(account_dir: Path) -> list[Path]:
    names = (
        "session.session",
        "session.session-journal",
        "session.session-wal",
        "session.session-shm",
    )
    return [account_dir / name for name in names if (account_dir / name).is_file()]


def _has_file_session(account_dir: Path) -> bool:
    return (account_dir / "session.session").is_file()


def _snapshot_session_state(account_dir: Path, index: int) -> Path | None:
    """Create a restricted recovery snapshot before replacing an existing session.

    The snapshot is never loaded automatically. It is an offline recovery copy,
    not another active client. The newest three snapshots are retained.
    """
    files = []
    store_path = account_dir / "sessions.json"
    if store_path.is_file():
        files.append(store_path)
    files.extend(_session_files(account_dir))
    if not files:
        return None

    recovery_root = account_dir / ".recovery"
    recovery_root.mkdir(parents=True, exist_ok=True)
    _restrict_file_permissions(recovery_root)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    target = recovery_root / f"relogin_{stamp}"
    target.mkdir(mode=0o700)
    try:
        for source in files:
            shutil.copy2(source, target / source.name)
            _restrict_file_permissions(target / source.name)
        manifest = {
            "schema": 1,
            "account_index": index,
            "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "purpose": "Pre-relogin recovery snapshot; do not run concurrently with the live account.",
            "files": [source.name for source in files],
        }
        (target / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        _restrict_file_permissions(target / "manifest.json")
        _restrict_file_permissions(target)
    except OSError:
        shutil.rmtree(target, ignore_errors=True)
        raise

    snapshots = sorted(
        (item for item in recovery_root.iterdir() if item.is_dir() and item.name.startswith("relogin_")),
        key=lambda item: item.name,
        reverse=True,
    )
    for old in snapshots[_RECOVERY_KEEP:]:
        shutil.rmtree(old, ignore_errors=True)
    return target


def _cleanup_if_empty(account_dir: Path) -> None:
    try:
        if account_dir.exists() and account_dir.is_dir() and not any(account_dir.iterdir()):
            account_dir.rmdir()
    except OSError:
        pass


def _cleanup_empty_account_dirs() -> None:
    """Remove empty numeric slots left by cancellation or unexpected exits."""
    for directory in _all_account_dirs():
        _cleanup_if_empty(directory)


# ---------------------------------------------------------------------------
# SessionStore and explicit TelegramClient factories
# ---------------------------------------------------------------------------


def _session_store(account_dir: Path, index: int):
    from Userbot.core.session_store import SessionStore
    return SessionStore(account_dir, index)


async def _load_store_strict(account_dir: Path, index: int):
    """Load an existing store without silently replacing corrupt data."""
    store = _session_store(account_dir, index)
    store_path = account_dir / "sessions.json"
    doc = await store.load()
    if store_path.exists() and doc is None:
        raise SessionStoreError(
            f"{store_path} exists but cannot be parsed. It was left untouched; restore or repair it first."
        )
    return store, doc


def _fingerprint_session(session: Any) -> str:
    """Return a non-reversible diagnostic fingerprint for an auth key.

    Phase 4 (F-05): Use full SHA-256 digest for identity comparisons.
    """
    return compute_auth_key_fingerprint(session)


def _make_telegram_client(cfg: dict[str, Any], session: Any):
    """Create a client from an explicit session source; never auto-select a key."""
    try:
        from telethon import TelegramClient
        from telethon.network.connection import ConnectionTcpAbridged
        from Userbot.core.connection_selector import connection_mode_kwargs
    except ImportError as exc:
        raise RuntimeError("Telethon or a required TeleWeave connection module is unavailable. Install project requirements.") from exc

    connection_settings = load_connection_settings(Paths.from_base(BASE_DIR))
    kwargs = {"connection": ConnectionTcpAbridged}
    kwargs.update(connection_mode_kwargs(connection_settings, default_connection=ConnectionTcpAbridged))
    return TelegramClient(session, cfg["api_id"], cfg["api_hash"], **kwargs)


def _string_session(raw: str):
    from telethon.sessions import StringSession
    value = raw.strip()
    if not value:
        raise ValueError("StringSession is empty")
    parsed = StringSession(value)
    if not getattr(parsed, "auth_key", None):
        raise ValueError("StringSession does not contain an authorization key")
    if not _fingerprint_session(parsed):
        raise ValueError("StringSession authorization key could not be inspected")
    return parsed


def _file_session_string(cfg: dict[str, Any], account_dir: Path) -> str:
    """Serialize an existing SQLite session without connecting to Telegram."""
    if not _has_file_session(account_dir):
        return ""
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    client = TelegramClient(str(account_dir / "session"), cfg["api_id"], cfg["api_hash"])
    try:
        if not getattr(client.session, "auth_key", None):
            return ""
        return StringSession.save(client.session)
    finally:
        try:
            client.session.close()
        except Exception:
            pass


async def _get_session_string(account_dir: Path, index: int | None = None) -> str:
    """Get active StringSession; migrate a legacy file session only if safe."""
    idx = index if index is not None else _parse_account_index(account_dir.name)
    if idx is None:
        raise ValueError(f"Invalid account directory: {account_dir}")
    cfg = _read_cfg(account_dir)
    if cfg is None:
        return ""
    store, doc = await _load_store_strict(account_dir, idx)
    if doc and doc.active and doc.active.string:
        return doc.active.string

    file_string = _file_session_string(cfg, account_dir)
    if not file_string:
        return ""

    file_fp = _fingerprint_session(_string_session(file_string))
    if doc and doc.standby and doc.standby.string:
        standby_fp = _fingerprint_session(_string_session(doc.standby.string))
        if file_fp and file_fp == standby_fp:
            raise SessionStoreError(
                "Legacy file session and stored Standby contain the same authorization key; migration was blocked."
            )

    # A legacy file session is the only Active source. Migrate it without
    # opening a network connection. Do not overwrite any valid Active entry.
    await store.set_active(file_string)
    _ok(f"Migrated legacy file session for account #{idx} into sessions.json.")
    return file_string


async def _commit_active_session(
    index: int,
    account_dir: Path,
    session_string: str,
    *,
    backup_existing: bool = True,
) -> str:
    """Atomically promote a newly authenticated StringSession to Active."""
    parsed = _string_session(session_string)
    fingerprint = _fingerprint_session(parsed)
    store, existing_doc = await _load_store_strict(account_dir, index)

    if existing_doc and existing_doc.active and existing_doc.active.string:
        old_fingerprint = _fingerprint_session(_string_session(existing_doc.active.string))
        if old_fingerprint and old_fingerprint == fingerprint:
            raise SessionStoreError(
                "The proposed replacement has the same authorization key as the previous Active session."
            )
    if existing_doc and existing_doc.standby and existing_doc.standby.string:
        standby_fingerprint = _fingerprint_session(_string_session(existing_doc.standby.string))
        if standby_fingerprint and standby_fingerprint == fingerprint:
            raise SessionStoreError(
                "The proposed Active session has the same authorization key as the stored Standby session."
            )

    has_legacy_file = _has_file_session(account_dir)
    if has_legacy_file:
        legacy_cfg = _read_cfg(account_dir)
        if legacy_cfg is None:
            raise SessionStoreError(
                "A legacy .session file exists but account.json cannot be read; replacement was stopped safely."
            )
        legacy_string = _file_session_string(legacy_cfg, account_dir)
        if legacy_string:
            legacy_fingerprint = _fingerprint_session(_string_session(legacy_string))
            if legacy_fingerprint and legacy_fingerprint == fingerprint:
                raise SessionStoreError(
                    "The proposed Active session matches the existing legacy file-session key; a replacement must create a different authorization."
                )

    recovery_snapshot = None
    if backup_existing and (
        (account_dir / "sessions.json").exists() or _has_file_session(account_dir)
    ):
        try:
            recovery_snapshot = _snapshot_session_state(account_dir, index)
            if recovery_snapshot:
                _info(f"Recovery snapshot created: {recovery_snapshot.relative_to(account_dir)}")
        except OSError as exc:
            raise SessionStoreError(
                f"Could not create a recovery snapshot; the previous session was not changed: {exc}"
            ) from exc

    # In-memory copy of the pre-commit store: rollback must work even when no
    # recovery snapshot was taken (backup_existing=False).
    _store_path_pre = account_dir / "sessions.json"
    prior_bytes: bytes | None = _store_path_pre.read_bytes() if _store_path_pre.is_file() else None

    try:
        await store.set_active(session_string)

        # Re-open through a fresh SessionStore instance to confirm durable state,
        # rather than trusting only the in-memory cache of the writer instance.
        verify_store = _session_store(account_dir, index)
        persisted = await verify_store.load()
        if not persisted or not persisted.active or not persisted.active.string:
            raise SessionStoreError("SessionStore did not return the newly committed Active session.")
        persisted_session = _string_session(persisted.active.string)
        if _fingerprint_session(persisted_session) != fingerprint:
            raise SessionStoreError("Persisted Active session fingerprint does not match the new session.")
    except Exception as exc:
        # Restore the pre-commit sessions.json snapshot where one existed. If
        # the account was legacy file-only, remove the newly created store so
        # the old file remains the only source of truth.
        store_path = account_dir / "sessions.json"
        old_store = recovery_snapshot / "sessions.json" if recovery_snapshot else None
        try:
            restore_tmp = account_dir / f"sessions.restore.{uuid.uuid4().hex}.tmp"
            if old_store and old_store.is_file():
                shutil.copy2(old_store, restore_tmp)
                _restrict_file_permissions(restore_tmp)
                os.replace(restore_tmp, store_path)
            elif prior_bytes is not None:
                restore_tmp.write_bytes(prior_bytes)
                _restrict_file_permissions(restore_tmp)
                os.replace(restore_tmp, store_path)
            else:
                # No store existed before this commit: do not leave a half-verified one behind.
                store_path.unlink(missing_ok=True)
        except OSError as rollback_exc:
            raise SessionStoreError(
                f"Session commit failed ({type(exc).__name__}) and automatic rollback also failed ({type(rollback_exc).__name__}). Preserve the .recovery folder."
            ) from rollback_exc
        raise

    _restrict_file_permissions(account_dir / "sessions.json")

    # Once the new StringSession is committed and reloaded, the old SQLite
    # file must no longer remain at the live fallback path. The exact old
    # files are already preserved in the recovery snapshot. Move the originals
    # beneath that snapshot so a missing/corrupt sessions.json cannot silently
    # reactivate the previous authorization through the legacy fallback.
    if has_legacy_file and recovery_snapshot is not None:
        retired_dir = recovery_snapshot / "retired_file_session"
        try:
            retired_dir.mkdir(exist_ok=True)
            for old_file in _session_files(account_dir):
                os.replace(old_file, retired_dir / old_file.name)
            _restrict_file_permissions(retired_dir)
            _info("Previous file-session fallback was retired into the recovery snapshot.")
        except OSError as exc:
            _warn(
                "New Active is committed, but one or more old SQLite session files could not be retired. "
                f"Inspect the account folder before restarting ({type(exc).__name__})."
            )
            _LOGGER.exception("Could not retire legacy session files for account %s", index)
    return fingerprint


async def _ensure_sessions_json_for_all() -> None:
    """Safe legacy migration helper; never overwrites an existing unreadable store."""
    for account_dir in _all_account_dirs():
        index = _parse_account_index(account_dir.name)
        if index is None:
            continue
        try:
            store, doc = await _load_store_strict(account_dir, index)
            if doc is None:
                cfg = _read_cfg(account_dir)
                active = _file_session_string(cfg, account_dir) if cfg and _has_file_session(account_dir) else ""
                await store.ensure_exists(active_string=active)
        except Exception as exc:
            _warn(f"Account #{index}: session store was not modified ({type(exc).__name__}).")
            _LOGGER.warning("Could not migrate session store for account %s: %s", index, type(exc).__name__)


async def _disconnect_client(client: Any, description: str = "Telegram client") -> None:
    if client is None:
        return
    try:
        connected = bool(client.is_connected())
    except Exception:
        connected = True
    if not connected:
        return
    try:
        await asyncio.wait_for(client.disconnect(), timeout=_DISCONNECT_TIMEOUT)
    except asyncio.TimeoutError:
        _warn(f"{description} did not finish disconnecting within {_DISCONNECT_TIMEOUT:g}s.")
        _LOGGER.error("Disconnect timeout: %s", description)
    except Exception as exc:
        _warn(f"Could not cleanly disconnect {description} ({type(exc).__name__}).")
        _LOGGER.exception("Disconnect failed: %s", description)


async def _probe_session(
    cfg: dict[str, Any], session_source: Any
) -> tuple[bool, str | None, str | None, str | None, int | None]:
    """Verify one explicit session source using exactly one client.

    Returns (valid, display_info, error_message, auth_key_fingerprint, Telegram user ID).
    """
    client = None
    try:
        client = _make_telegram_client(cfg, session_source)
        await asyncio.wait_for(client.connect(), timeout=_CONNECT_TIMEOUT)
        authorized = await asyncio.wait_for(client.is_user_authorized(), timeout=_GET_ME_TIMEOUT)
        if not authorized:
            return False, None, "Session is not authorized.", _fingerprint_session(client.session), None
        me = await asyncio.wait_for(client.get_me(), timeout=_GET_ME_TIMEOUT)
        if me is None:
            return False, None, "Telegram returned no account identity.", _fingerprint_session(client.session), None
        info = f"{getattr(me, 'first_name', '') or 'Telegram user'} (ID: {me.id})"
        username = getattr(me, "username", None)
        if username:
            info += f", @{username}"
        return True, info, None, _fingerprint_session(client.session), int(me.id)
    except asyncio.TimeoutError:
        return False, None, "Telegram request timed out.", None, None
    except Exception as exc:
        if type(exc).__name__ == "AuthKeyDuplicatedError":
            message = "AUTH_KEY_DUPLICATED: this authorization key is being used by overlapping connections. Telegram may have revoked it."
        elif type(exc).__name__ in {"AuthKeyUnregisteredError", "SessionRevokedError", "AuthKeyNotFound"}:
            message = f"Telegram authorization key is revoked or unregistered ({type(exc).__name__})."
        else:
            message = f"{type(exc).__name__}: {str(exc)[:240]}"
        return False, None, message, None, None
    finally:
        await _disconnect_client(client, "verification client")


async def _verify_session_with_connection_manager(
    cfg: dict[str, Any],
    account_dir: Path,
    index: int,
    *,
    session_string: str | None = None,
    file_session: bool = False,
) -> tuple[bool, str | None, str | None, str | None, int | None]:
    """
    Verify session using ConnectionManager.

    For Active sessions: uses run_active_health_check (no new connection).
    For explicit session strings: uses probe_standby with fingerprint check.
    """
    manager = get_connection_manager()
    connection_settings = load_connection_settings(Paths.from_base(BASE_DIR))
    account_config = _make_account_config(index, cfg, account_dir)
    expected_user_id = account_config.two_fa.user_id if account_config.two_fa.user_id else None

    if session_string:
        # Explicit session string - use probe_standby
        from telethon.sessions import StringSession
        session = StringSession(session_string)
        fingerprint = compute_auth_key_fingerprint(session)
        if not fingerprint:
            return False, None, "Session string does not contain valid authorization key.", None, None

        # Use probe_standby for verification (connect, verify, disconnect)
        is_healthy, probed_fp = await manager.probe_standby(
            account_config,
            connection_settings,
            session_string,
            active_fingerprint="",  # No active to compare against for standalone verify
            expected_user_id=expected_user_id,
        )
        if not is_healthy:
            return False, None, "Session verification failed.", fingerprint, None

        # If healthy, get me info
        client = _make_telegram_client(cfg, session)
        try:
            await asyncio.wait_for(client.connect(), timeout=_CONNECT_TIMEOUT)
            me = await asyncio.wait_for(client.get_me(), timeout=_GET_ME_TIMEOUT)
            info = f"{getattr(me, 'first_name', '') or 'Telegram user'} (ID: {me.id})"
            username = getattr(me, "username", None)
            if username:
                info += f", @{username}"
            return True, info, None, fingerprint, int(me.id)
        finally:
            await _disconnect_client(client, "verification client")

    elif file_session and _has_file_session(account_dir):
        # Legacy file session - use direct probe
        source = str(account_dir / "session")
        return await _probe_session(cfg, source)

    else:
        # Active session from sessions.json - use health check
        raw = await _get_session_string(account_dir, index)
        if not raw:
            return False, None, "No Active session is stored.", None, None

        fingerprint = fingerprint_from_string_session(raw)
        if not fingerprint:
            return False, None, "Session string does not contain valid authorization key.", None, None

        is_healthy = await manager.run_active_health_check(fingerprint)
        if not is_healthy:
            return False, None, "Active session health check failed.", fingerprint, None

        # If healthy, get me info
        source = _string_session(raw)
        client = _make_telegram_client(cfg, source)
        try:
            await asyncio.wait_for(client.connect(), timeout=_CONNECT_TIMEOUT)
            me = await asyncio.wait_for(client.get_me(), timeout=_GET_ME_TIMEOUT)
            info = f"{getattr(me, 'first_name', '') or 'Telegram user'} (ID: {me.id})"
            username = getattr(me, "username", None)
            if username:
                info += f", @{username}"
            return True, info, None, fingerprint, int(me.id)
        finally:
            await _disconnect_client(client, "verification client")


# ---------------------------------------------------------------------------
# Session backup status and display
# ---------------------------------------------------------------------------


def _format_label(label: str | None, phone: str | None) -> str:
    if label:
        return str(label)
    if phone:
        return f"({str(phone)[-4:]})"
    return "-"


async def _session_status(account_dir: Path, cfg: dict[str, Any] | None = None) -> tuple[str, bool]:
    index = _parse_account_index(account_dir.name)
    if index is None:
        return "invalid account directory", False
    file_present = _has_file_session(account_dir)
    store_path = account_dir / "sessions.json"
    try:
        store, doc = await _load_store_strict(account_dir, index)
    except Exception as exc:
        return f"store error ({type(exc).__name__})", False

    active_present = bool(doc and doc.active and doc.active.string)
    standby_present = bool(doc and doc.standby and doc.standby.string)
    pieces = []
    if active_present:
        pieces.append("active string stored (unverified)")
    elif file_present:
        pieces.append("legacy file present (unverified)")
    else:
        pieces.append("no active session")
    if standby_present:
        pieces.append("standby stored (unverified)")
    if file_present and active_present:
        pieces.append("legacy file also present; not a second session")
    return "; ".join(pieces), active_present or file_present


async def _list_accounts(verbose: bool = True) -> list[Path]:
    dirs = _all_account_dirs()
    if not dirs:
        _warn("No accounts found.")
        return dirs
    if not verbose:
        return dirs

    rows: list[tuple[str, str, str, str, str]] = []
    for directory in dirs:
        cfg = _read_cfg(directory)
        if cfg is None:
            rows.append((directory.name, "INVALID CONFIG", "-", "-", "unavailable"))
            continue
        label = _format_label(cfg.get("label"), cfg.get("phone"))
        phone = str(cfg.get("phone") or "N/A")
        api_id = str(cfg.get("api_id", "N/A"))
        status, _ = await _session_status(directory, cfg)
        rows.append((directory.name, label, phone, api_id, status))

    widths = [4, 20, 18, 12, 24]
    headers = ("#", "Label", "Phone", "API ID", "Session status (storage only)")
    print()
    print("  " + "  ".join(f"{value:<{widths[i]}}" for i, value in enumerate(headers)))
    _sep()
    for row in rows:
        values = list(row)
        print("  " + "  ".join(f"{str(value)[:widths[i]]:<{widths[i]}}" for i, value in enumerate(values)))
    print()
    _info("Stored does not mean Telegram-verified. Use Verify for a controlled network check.")
    return dirs


# ---------------------------------------------------------------------------
# Account input and login flows
# ---------------------------------------------------------------------------


def _collect_info(index: int, existing: dict[str, Any] | None = None) -> dict[str, Any] | None:
    _print_header(f"{'Edit' if existing else 'New'} Account #{index}")
    if not existing:
        _info("Get API credentials from https://my.telegram.org/apps")
        print()

    default_id = str(existing.get("api_id", "")) if existing else ""
    api_id: int | None = None
    for attempt in range(1, _MAX_RETRIES + 1):
        raw = _ask("api_id", default=default_id)
        api_id = _validate_api_id(raw)
        if api_id is not None:
            break
        _err(f"api_id must be an integer from {_API_ID_MIN:,} to {_API_ID_MAX:,} (attempt {attempt}/{_MAX_RETRIES}).")
    if api_id is None:
        _err("Too many invalid api_id attempts.")
        return None

    default_hash = str(existing.get("api_hash", "")) if existing else ""
    api_hash: str | None = None
    for attempt in range(1, _MAX_RETRIES + 1):
        raw = _ask(
            "api_hash (input hidden; Enter keeps existing value)",
            default=default_hash,
            secret=True,
            show_default=False,
        )
        api_hash = _validate_api_hash(raw)
        if api_hash is not None:
            break
        _err(f"api_hash must contain exactly 32 hexadecimal characters (attempt {attempt}/{_MAX_RETRIES}).")
    if api_hash is None:
        _err("Too many invalid api_hash attempts.")
        return None

    default_phone = str(existing.get("phone", "")) if existing else ""
    phone: str | None = None
    for attempt in range(1, _MAX_RETRIES + 1):
        raw = _ask("Phone number in international format (e.g. +989123456789)", default=default_phone)
        phone = _normalize_phone(raw)
        if phone is not None:
            break
        _err(f"Phone must be E.164 (+ followed by 7-15 digits) (attempt {attempt}/{_MAX_RETRIES}).")
    if phone is None:
        _err("Too many invalid phone attempts.")
        return None

    default_label = str(existing.get("label", "")) if existing else ""
    raw_label = _ask("Label / nickname (optional; '-' clears on edit)", default=default_label)
    label = "" if existing and raw_label == "-" else _validate_label(raw_label)

    print()
    _ok(f"api_id: {api_id}")
    _ok("api_hash: configured (value hidden)")
    _ok(f"phone: {phone}")
    if label:
        _ok(f"label: {label}")
    else:
        _info("label: not set")
    return {"api_id": api_id, "api_hash": api_hash, "phone": phone, "label": label}


async def _save_user_metadata(cfg: dict[str, Any], account_dir: Path, user: Any) -> None:
    cfg.setdefault("two_fa", {})["user_id"] = int(user.id)
    if not _write_cfg(account_dir, cfg):
        _warn("Account metadata could not be updated; the new Session is still saved in sessions.json.")


async def _login_with_2fa(
    index: int,
    cfg: dict[str, Any],
    account_dir: Path,
    two_fa_password: str = "",
) -> bool:
    """Create a genuinely new auth key; persist it only after successful login."""
    try:
        from telethon import errors as tl_errors
        from telethon.sessions import StringSession
    except ImportError:
        _err("Telethon is not installed. Run: pip install -r requirements.txt")
        return False

    # Preflight the existing store. If it is corrupt, abort before making any
    # changes and never let SessionStore.set_active overwrite it implicitly.
    try:
        await _load_store_strict(account_dir, index)
    except SessionStoreError as exc:
        _err(str(exc))
        return False

    # Create provisional lease for the new authorization
    manager = get_connection_manager()
    account_config = _make_account_config(index, cfg, account_dir)
    lease_id = manager.create_provisional_lease(account_config)

    client = None
    label = cfg.get("label") or cfg.get("phone", "?")
    _print_header(f"Login - Account #{index}")
    _info(f"Creating a fresh authorization for {label}.")
    _info("The existing Active/Standby data will remain untouched until the new login succeeds.")

    try:
        # Explicit empty StringSession: never load the existing active key here.
        client = _make_telegram_client(cfg, StringSession())
        await asyncio.wait_for(client.connect(), timeout=_CONNECT_TIMEOUT)
        authorized = await asyncio.wait_for(client.is_user_authorized(), timeout=_GET_ME_TIMEOUT)
        if authorized:
            _warn("The new login client unexpectedly became authorized before sign-in; stopping safely.")
            return False

        _info(f"Requesting verification code for {cfg['phone']}...")
        code_sent = False
        for attempt in range(1, _MAX_RETRIES + 1):
            try:
                await asyncio.wait_for(
                    client.send_code_request(cfg["phone"]),
                    timeout=_CODE_REQUEST_TIMEOUT,
                )
                code_sent = True
                break
            except asyncio.TimeoutError:
                _warn(f"Code request timed out (attempt {attempt}/{_MAX_RETRIES}).")
            except Exception as exc:
                if hasattr(tl_errors, "FloodError") and isinstance(exc, tl_errors.FloodError):
                    wait_seconds = int(getattr(exc, "seconds", 0) or 0)
                    if wait_seconds > _MAX_FLOOD_WAIT:
                        _err(f"Telegram requested a {wait_seconds}s wait. Retry later; no session data was changed.")
                        return False
                    _warn(f"Telegram rate limit: waiting {wait_seconds}s.")
                    await asyncio.sleep(max(1, wait_seconds))
                    continue
                if type(exc).__name__ in {"PhoneNumberInvalidError", "PhoneNumberBannedError"}:
                    _err(f"Telegram rejected this phone number ({type(exc).__name__}).")
                else:
                    _err(f"Could not request a verification code ({type(exc).__name__}).")
                _LOGGER.warning("Code request failed for account %s: %s", index, type(exc).__name__)
                return False
        if not code_sent:
            _err("Could not request a verification code after the retry limit.")
            return False

        code_accepted = False
        needs_2fa = False
        for attempt in range(1, _MAX_RETRIES + 1):
            code = await _ask_async("Verification code (input hidden; spaces are allowed)", secret=True)
            code = re.sub(r"\s+", "", _normalize_digits(code))
            if not code or not _is_ascii_digits(code) or not 4 <= len(code) <= 8:
                _err(f"Enter the numeric code supplied by Telegram (attempt {attempt}/{_MAX_RETRIES}).")
                continue
            try:
                await asyncio.wait_for(
                    client.sign_in(phone=cfg["phone"], code=code),
                    timeout=_SIGNIN_TIMEOUT,
                )
                code_accepted = True
                break
            except Exception as exc:
                if type(exc).__name__ == "SessionPasswordNeededError":
                    code_accepted = True
                    needs_2fa = True
                    break
                if type(exc).__name__ == "PhoneCodeInvalidError":
                    _err(f"Invalid verification code (attempt {attempt}/{_MAX_RETRIES}).")
                    continue
                if type(exc).__name__ == "PhoneCodeExpiredError":
                    _err("The code expired. Restart login to request a fresh code.")
                    return False
                if isinstance(exc, asyncio.TimeoutError):
                    # A timeout is ambiguous: Telegram may have accepted the
                    # code. Check authorization before asking for another one.
                    try:
                        authorized_after_timeout = await asyncio.wait_for(
                            client.is_user_authorized(), timeout=_GET_ME_TIMEOUT
                        )
                    except Exception:
                        _err("Sign-in timed out and authorization state is unknown; stopping without retrying the code.")
                        return False
                    if authorized_after_timeout:
                        code_accepted = True
                        break
                    _warn(f"Sign-in timed out; Telegram reports not authorized (attempt {attempt}/{_MAX_RETRIES}).")
                    continue
                _err(f"Sign-in failed ({type(exc).__name__}).")
                _LOGGER.warning("Sign-in failed for account %s: %s", index, type(exc).__name__)
                return False

        if not code_accepted:
            _err("The verification code was not accepted.")
            return False

        # Only an explicit SessionPasswordNeededError triggers the 2FA flow.
        if needs_2fa:
            _warn("Telegram requires the account's two-step verification password.")
            password = two_fa_password
            password_ok = False
            if password:
                try:
                    await asyncio.wait_for(client.sign_in(password=password), timeout=_SIGNIN_TIMEOUT)
                    password_ok = True
                except Exception as exc:
                    if type(exc).__name__ == "PasswordHashInvalidError":
                        _warn("The stored 2FA password was rejected; enter it manually.")
                    else:
                        _warn(f"Stored 2FA password could not be used ({type(exc).__name__}); enter it manually.")
            for attempt in range(1, _MAX_RETRIES + 1):
                if password_ok:
                    break
                password = await _ask_async("Telegram 2FA password (input hidden)", secret=True)
                if not password:
                    _err("Password cannot be empty.")
                    continue
                try:
                    await asyncio.wait_for(client.sign_in(password=password), timeout=_SIGNIN_TIMEOUT)
                    password_ok = True
                    break
                except Exception as exc:
                    if type(exc).__name__ == "PasswordHashInvalidError":
                        _err(f"Incorrect 2FA password (attempt {attempt}/{_MAX_RETRIES}).")
                    elif isinstance(exc, asyncio.TimeoutError):
                        _err("2FA sign-in timed out; checking authorization before retrying.")
                        try:
                            password_ok = await asyncio.wait_for(client.is_user_authorized(), timeout=_GET_ME_TIMEOUT)
                        except Exception:
                            return False
                        if password_ok:
                            break
                    else:
                        _err(f"2FA sign-in failed ({type(exc).__name__}).")
                        return False
            if not password_ok:
                _err("2FA verification failed; the previous session remains unchanged.")
                return False

        authorized = await asyncio.wait_for(client.is_user_authorized(), timeout=_GET_ME_TIMEOUT)
        if not authorized:
            _err("Telegram did not confirm authorization. The previous session remains unchanged.")
            return False
        me = await asyncio.wait_for(client.get_me(), timeout=_GET_ME_TIMEOUT)
        if me is None:
            _err("Telegram authorized the client but returned no user identity; refusing to commit.")
            return False

        new_string = StringSession.save(client.session)
        if not new_string:
            _err("Could not serialize the newly authenticated session; the previous session remains unchanged.")
            return False

        # Bind provisional lease to actual fingerprint
        new_fingerprint = compute_auth_key_fingerprint(client.session)
        if not new_fingerprint:
            _err("Could not compute fingerprint for new session.")
            return False

        if not manager.bind_lease_to_fingerprint(lease_id, new_fingerprint):
            _err("New authorization key conflicts with existing session.")
            return False

        try:
            fingerprint = await _commit_active_session(index, account_dir, new_string, backup_existing=True)
        except Exception as exc:
            _err(f"Could not commit the new session ({type(exc).__name__}): {exc}")
            _LOGGER.exception("Could not persist new Active session for account %s", index)
            return False

        await _save_user_metadata(cfg, account_dir, me)
        _ok(f"Login successful - {me.first_name} (ID: {me.id}).")
        _info(f"New authorization fingerprint: {fingerprint}")
        _ok("New Active session was saved and reloaded successfully.")
        _info("The old session was not logged out automatically; the recovery snapshot is offline and is never loaded by the application.")
        return True

    except asyncio.TimeoutError:
        _err("Telegram connection timed out. Existing Active/Standby data was not modified.")
        return False
    except KeyboardInterrupt:
        print()
        _warn("Login cancelled. Existing Active/Standby data was not modified.")
        return False
    except Exception as exc:
        _err(f"Login failed ({type(exc).__name__}): {str(exc)[:200]}")
        _LOGGER.exception("Unexpected login failure for account %s", index)
        return False
    finally:
        await _disconnect_client(client, f"login client for account {index}")
        manager.release_lease(lease_id)


async def _login(index: int, cfg: dict[str, Any], account_dir: Path) -> bool:
    return await _login_with_2fa(index, cfg, account_dir, "")


# ---------------------------------------------------------------------------
# Session Rotation integration
# ---------------------------------------------------------------------------


async def _setup_rotation_for_account(
    index: int,
    account_dir: Path,
    session_string: str | None = None,
) -> None:
    """Validate the persisted Active slot and defer standby provisioning to app startup.

    SessionRotator.ensure_standby() is invoked by the main application after
    its Active client is connected. The CLI intentionally does not create an
    untracked background task: asyncio.run() would cancel it at exit, and the
    rotator's automated code retrieval expects the running Active client.
    """
    store, doc = await _load_store_strict(account_dir, index)
    if session_string and (not doc or not doc.active or doc.active.string != session_string):
        raise SessionStoreError(
            "The supplied session does not match the persisted Active slot; refusing an implicit role change."
        )
    if not doc or not doc.active or not doc.active.string:
        _warn("No Active session is persisted; Session Rotation setup is deferred.")
        return
    _ok("Active session is persisted.")
    if doc.standby and doc.standby.string:
        try:
            active_fp = _fingerprint_session(_string_session(doc.active.string))
            standby_fp = _fingerprint_session(_string_session(doc.standby.string))
            if active_fp and active_fp == standby_fp:
                _err("Active and Standby contain the same authorization key. Standby must be recreated by the main application.")
            else:
                _ok("A separate Standby credential is stored (not network-verified here).")
        except Exception:
            _warn("Standby string could not be inspected; it was not modified.")
    else:
        _info("Standby provisioning will be handled by SessionRotator during the next main application startup.")


# ---------------------------------------------------------------------------
# Account creation and import
# ---------------------------------------------------------------------------


async def _action_add() -> None:
    _print_header("Add New Account")
    print(f"  {C.BOLD}How do you want to add this account?{C.RESET}")
    print("    1  Full login (phone + code; creates a new authorization)")
    print("    2  Import existing StringSession (no new login)")
    print("    3  Cancel")
    choice = _ask("Choice", default="1")
    if choice == "1":
        await _action_add_full()
    elif choice == "2":
        await _action_add_string()
    elif choice == "3":
        _info("Add cancelled.")
    else:
        _err(f"Unknown choice: {choice!r}.")


async def _action_add_full() -> None:
    index = _next_index()
    account_dir = ACCOUNTS_DIR / str(index)
    cfg = _collect_info(index)
    if cfg is None:
        _cleanup_if_empty(account_dir)
        return
    if not _write_cfg(account_dir, cfg):
        _cleanup_if_empty(account_dir)
        return

    if not _confirm("Create a new Telegram session now?", default=True):
        _info(f"Account #{index} configuration saved without a session.")
        return

    success = await _login(index, cfg, account_dir)
    if success:
        _ok(f"Account #{index} added successfully.")
        await _setup_rotation_for_account(index, account_dir)
    else:
        _warn(f"Account #{index} configuration was retained; no new session was committed.")
        _info("Run Re-login after resolving the issue to create a session.")


async def _find_duplicate_session_owner(fingerprint: str, *, exclude_index: int | None = None) -> tuple[int, str] | None:
    """Find another account slot already storing this authorization key."""
    from telethon.sessions import StringSession
    for directory in _all_account_dirs():
        index = _parse_account_index(directory.name)
        if index is None or index == exclude_index:
            continue
        store_path = directory / "sessions.json"
        if store_path.exists():
            store, doc = await _load_store_strict(directory, index)
            if doc:
                for role in ("active", "standby"):
                    slot = getattr(doc, role, None)
                    if slot and slot.string:
                        try:
                            other_fp = _fingerprint_session(_string_session(slot.string))
                        except Exception as exc:
                            raise SessionStoreError(
                                f"Account #{index} has an unreadable {role} StringSession; duplicate checking cannot continue."
                            ) from exc
                        if other_fp == fingerprint:
                            return index, role
        if _has_file_session(directory):
            cfg = _read_cfg(directory)
            if cfg is None:
                raise SessionStoreError(
                    f"Account #{index} has a legacy .session file but its account.json is unreadable; duplicate checking cannot continue."
                )
            try:
                raw = _file_session_string(cfg, directory)
                if raw and _fingerprint_session(StringSession(raw)) == fingerprint:
                    return index, "legacy file session"
            except Exception as exc:
                raise SessionStoreError(
                    f"Account #{index} has a legacy file session that cannot be inspected; duplicate checking cannot continue."
                ) from exc
    return None


async def _action_add_string() -> None:
    _print_header("Import Existing StringSession")
    index = _next_index()
    account_dir = ACCOUNTS_DIR / str(index)

    api_id: int | None = None
    for attempt in range(1, _MAX_RETRIES + 1):
        api_id = _validate_api_id(_ask("api_id"))
        if api_id is not None:
            break
        _err(f"Invalid api_id (attempt {attempt}/{_MAX_RETRIES}).")
    if api_id is None:
        _cleanup_if_empty(account_dir)
        return

    api_hash: str | None = None
    for attempt in range(1, _MAX_RETRIES + 1):
        api_hash = _validate_api_hash(_ask("api_hash (input hidden)", secret=True))
        if api_hash is not None:
            break
        _err(f"Invalid api_hash (attempt {attempt}/{_MAX_RETRIES}).")
    if api_hash is None:
        _cleanup_if_empty(account_dir)
        return

    raw_session = _ask("Paste Telethon StringSession (input hidden)", secret=True).strip()
    try:
        parsed = _string_session(raw_session)
    except Exception as exc:
        _err(f"StringSession is malformed: {type(exc).__name__}.")
        _cleanup_if_empty(account_dir)
        return

    fingerprint = _fingerprint_session(parsed)
    try:
        duplicate = await _find_duplicate_session_owner(fingerprint)
    except SessionStoreError as exc:
        _err(f"Cannot safely check for duplicate sessions: {exc}")
        _cleanup_if_empty(account_dir)
        return
    if duplicate:
        _err(f"This authorization key is already stored as {duplicate[1]} in account #{duplicate[0]}.")
        _warn("Import was stopped to avoid using one authorization key from multiple account slots.")
        _cleanup_if_empty(account_dir)
        return

    cfg: dict[str, Any] = {
        "api_id": api_id,
        "api_hash": api_hash,
        "phone": "",
        "label": _validate_label(_ask("Label / nickname (optional)")),
    }
    if not _confirm(
        "Before connecting: confirm this StringSession is not active in another device, installation, or process.",
        default=False,
    ):
        _cleanup_if_empty(account_dir)
        return

    # Create provisional lease for the import
    manager = get_connection_manager()
    account_config = _make_account_config(index, cfg, account_dir)
    lease_id = manager.create_provisional_lease(account_config)

    client = None
    try:
        _info("Verifying the exact StringSession you supplied...")
        client = _make_telegram_client(cfg, parsed)
        await asyncio.wait_for(client.connect(), timeout=_CONNECT_TIMEOUT)
        authorized = await asyncio.wait_for(client.is_user_authorized(), timeout=_GET_ME_TIMEOUT)
        if not authorized:
            _err("The supplied StringSession is not authorized. No account files were created.")
            return
        me = await asyncio.wait_for(client.get_me(), timeout=_GET_ME_TIMEOUT)
        if me is None:
            _err("Telegram returned no user identity; import was not committed.")
            return
        cfg["phone"] = f"+{me.phone}" if getattr(me, "phone", None) else ""
        cfg.setdefault("two_fa", {})["user_id"] = int(me.id)
        from telethon.sessions import StringSession
        actual_string = StringSession.save(client.session)
        actual_fp = _fingerprint_session(client.session)
        if actual_fp != fingerprint:
            _err("The connected session fingerprint differs from the imported credential; import was stopped.")
            return

        # Bind provisional lease to actual fingerprint
        if not manager.bind_lease_to_fingerprint(lease_id, actual_fp):
            _err("Imported authorization key conflicts with existing session.")
            return
    except asyncio.TimeoutError:
        _err("StringSession verification timed out. No account files were created.")
        return
    except Exception as exc:
        if type(exc).__name__ == "AuthKeyDuplicatedError":
            _err("AUTH_KEY_DUPLICATED: the supplied key is already being used by another connection.")
        else:
            _err(f"StringSession verification failed ({type(exc).__name__}).")
        _LOGGER.warning("StringSession import verification failed: %s", type(exc).__name__)
        return
    finally:
        await _disconnect_client(client, "StringSession import verifier")
        manager.release_lease(lease_id)

    if not _write_cfg(account_dir, cfg):
        _err("Account configuration could not be saved. The reserved account directory was retained for inspection.")
        return
    try:
        await _commit_active_session(index, account_dir, actual_string, backup_existing=False)
    except Exception as exc:
        _err(f"Could not persist imported account ({type(exc).__name__}): {exc}")
        _warn("The account directory was retained. Do not start this account until sessions.json has been inspected and repaired.")
        _LOGGER.exception("StringSession persistence failed for new account %s", index)
        return

    _ok(f"Account #{index} imported successfully: {me.first_name} (ID: {me.id}).")
    if cfg.get("phone"):
        _info(f"Phone: {cfg['phone']}")
    await _setup_rotation_for_account(index, account_dir, actual_string)


# ---------------------------------------------------------------------------
# Re-login flows: new auth key first, old state preserved until commit
# ---------------------------------------------------------------------------


async def _action_relogin() -> None:
    _print_header("Re-login Account")
    dirs = await _list_accounts(verbose=True)
    if not dirs:
        return
    index = _parse_account_index(_ask("Account number to re-login"))
    if index is None:
        _err("Invalid account number.")
        return
    account_dir = ACCOUNTS_DIR / str(index)
    cfg = _read_cfg(account_dir)
    if cfg is None:
        _err(f"accounts/{index}/account.json is missing or invalid.")
        return

    print("  1  Standard re-login (request a new code by phone)")
    print("  2  Full re-login (request code, then retrieve it from the current Telegram session)")
    print("  3  Cancel")
    choice = _ask("Method", default="1")
    if choice == "1":
        await _action_relogin_standard(index, account_dir, cfg)
    elif choice == "2":
        await _action_relogin_full(index, account_dir, cfg)
    elif choice == "3":
        _info("Re-login cancelled.")
    else:
        _err("Unknown method.")


async def _obtain_2fa_password(cfg: dict[str, Any]) -> str:
    two_fa = cfg.get("two_fa") if isinstance(cfg.get("two_fa"), dict) else {}
    stored = str(two_fa.get("password") or "")
    if stored:
        _info("A saved 2FA password is configured; it will be tried without displaying it.")
    return stored

async def _complete_new_auth(
    index: int,
    account_dir: Path,
    cfg: dict[str, Any],
    *,
    code: str | None = None,
    phone_code_hash: str | None = None,
    preconnected_client: Any | None = None,
    provisional_lease_id: str | None = None,
) -> bool:
    """Complete sign-in on an empty StringSession, then atomically commit it."""
    from telethon.sessions import StringSession
    from telethon import errors as tl_errors

    manager = get_connection_manager()
    connection_settings = load_connection_settings(Paths.from_base(BASE_DIR))
    account_config = _make_account_config(index, cfg, account_dir)

    new_client = preconnected_client
    try:
        # New authorization key by construction; do not use _get_session_string.
        # Full re-login may pass the same empty-session client that requested
        # the code, preserving its phone_code_hash context and avoiding an
        # unnecessary second connection. Standard re-login creates one here.
        if new_client is None:
            new_client = _make_telegram_client(cfg, StringSession())
        try:
            already_connected = bool(new_client.is_connected())
        except Exception:
            already_connected = False
        if not already_connected:
            await asyncio.wait_for(new_client.connect(), timeout=_CONNECT_TIMEOUT)

        needs_2fa = False
        if code is None:
            _info(f"Requesting a fresh login code for {cfg['phone']}...")
            sent = None
            for request_attempt in range(1, _MAX_RETRIES + 1):
                try:
                    sent = await asyncio.wait_for(
                        new_client.send_code_request(cfg["phone"]),
                        timeout=_CODE_REQUEST_TIMEOUT,
                    )
                    break
                except Exception as exc:
                    if hasattr(tl_errors, "FloodError") and isinstance(exc, tl_errors.FloodError):
                        wait_seconds = int(getattr(exc, "seconds", 0) or 0)
                        if wait_seconds > _MAX_FLOOD_WAIT:
                            _err(f"Telegram requested a {wait_seconds}s FloodWait. Retry later; no session state was changed.")
                            return False
                        _warn(f"Telegram rate-limited the code request. Waiting {max(1, wait_seconds)}s.")
                        await asyncio.sleep(max(1, wait_seconds))
                        continue
                    if isinstance(exc, asyncio.TimeoutError):
                        _err("Code request timed out; its delivery state is uncertain. Start a fresh login attempt instead of sending duplicate requests.")
                        return False
                    _err(f"Could not request a verification code ({type(exc).__name__}).")
                    return False
            if sent is None:
                _err("Could not request a verification code after the retry limit.")
                return False
            phone_code_hash = getattr(sent, "phone_code_hash", None)
            if not phone_code_hash:
                _err("Telegram did not return a phone_code_hash.")
                return False
            for attempt in range(1, _MAX_RETRIES + 1):
                code = await _ask_async("Verification code (input hidden)", secret=True)
                code = re.sub(r"\s+", "", _normalize_digits(code))
                if not code or not _is_ascii_digits(code) or not 4 <= len(code) <= 8:
                    _err(f"Invalid code format (attempt {attempt}/{_MAX_RETRIES}).")
                    continue
                try:
                    await asyncio.wait_for(
                        new_client.sign_in(phone=cfg["phone"], code=code, phone_code_hash=phone_code_hash),
                        timeout=_SIGNIN_TIMEOUT,
                    )
                    break
                except Exception as exc:
                    if type(exc).__name__ == "SessionPasswordNeededError":
                        needs_2fa = True
                        break
                    if type(exc).__name__ == "PhoneCodeInvalidError":
                        _err(f"Invalid code (attempt {attempt}/{_MAX_RETRIES}).")
                        continue
                    if type(exc).__name__ == "PhoneCodeExpiredError":
                        _err("Code expired; start a new re-login to request another code.")
                        return False
                    if isinstance(exc, asyncio.TimeoutError):
                        try:
                            if await asyncio.wait_for(new_client.is_user_authorized(), timeout=_GET_ME_TIMEOUT):
                                break
                        except Exception:
                            _err("Sign-in result is ambiguous; stopping without clearing the previous session.")
                            return False
                        _warn("Sign-in timed out and the new client is not authorized yet.")
                        continue
                    raise
                else:
                    break
            else:
                _err("Verification code retry limit reached.")
                return False
        else:
            if not phone_code_hash:
                _err("Missing phone_code_hash for full re-login.")
                return False
            try:
                await asyncio.wait_for(
                    new_client.sign_in(phone=cfg["phone"], code=code, phone_code_hash=phone_code_hash),
                    timeout=_SIGNIN_TIMEOUT,
                )
            except Exception as exc:
                if type(exc).__name__ == "SessionPasswordNeededError":
                    needs_2fa = True
                else:
                    raise

        authorized = await asyncio.wait_for(new_client.is_user_authorized(), timeout=_GET_ME_TIMEOUT)
        if not authorized and not needs_2fa:
            # Some Telethon versions may not raise the password-needed error
            # until sign_in(password=...) is called. Do not guess: ask whether
            # Telegram explicitly reported the 2FA condition above only.
            _err("Telegram did not confirm the new authorization.")
            return False

        if needs_2fa:
            stored_password = await _obtain_2fa_password(cfg)
            password_ok = False
            if stored_password:
                try:
                    await asyncio.wait_for(new_client.sign_in(password=stored_password), timeout=_SIGNIN_TIMEOUT)
                    password_ok = True
                except Exception as exc:
                    if type(exc).__name__ != "PasswordHashInvalidError":
                        _warn(f"Saved 2FA password failed ({type(exc).__name__}); enter it manually.")
            for attempt in range(1, _MAX_RETRIES + 1):
                if password_ok:
                    break
                password = await _ask_async("Telegram 2FA password (input hidden)", secret=True)
                if not password:
                    _err("Password cannot be empty.")
                    continue
                try:
                    await asyncio.wait_for(new_client.sign_in(password=password), timeout=_SIGNIN_TIMEOUT)
                    password_ok = True
                    break
                except Exception as exc:
                    if type(exc).__name__ == "PasswordHashInvalidError":
                        _err(f"Incorrect 2FA password (attempt {attempt}/{_MAX_RETRIES}).")
                    elif isinstance(exc, asyncio.TimeoutError):
                        try:
                            password_ok = await asyncio.wait_for(new_client.is_user_authorized(), timeout=_GET_ME_TIMEOUT)
                        except Exception:
                            _err("2FA sign-in timed out and authorization state is unknown; stopping safely.")
                            return False
                        if password_ok:
                            break
                        _err("2FA sign-in timed out; Telegram reports the new client is not authorized.")
                    else:
                        _err(f"2FA sign-in failed ({type(exc).__name__}).")
                        return False
            if not password_ok:
                _err("2FA verification failed; previous session was preserved.")
                return False

        authorized = await asyncio.wait_for(new_client.is_user_authorized(), timeout=_GET_ME_TIMEOUT)
        if not authorized:
            _err("Telegram did not confirm the replacement session.")
            return False
        me = await asyncio.wait_for(new_client.get_me(), timeout=_GET_ME_TIMEOUT)
        if me is None:
            _err("Could not retrieve Telegram account identity.")
            return False
        existing_two_fa = cfg.get("two_fa") if isinstance(cfg.get("two_fa"), dict) else {}
        expected_user_id = existing_two_fa.get("user_id")
        if expected_user_id and int(expected_user_id) != int(me.id):
            _err("The replacement login belongs to a different Telegram user. Existing session data was not changed.")
            return False
        new_string = StringSession.save(new_client.session)

        # Use ConnectionManager to bind the new fingerprint
        new_fingerprint = compute_auth_key_fingerprint(new_client.session)
        if not new_fingerprint:
            _err("Could not compute fingerprint for new session.")
            return False

        # Bind provisional lease if provided
        if provisional_lease_id:
            if not manager.bind_lease_to_fingerprint(provisional_lease_id, new_fingerprint):
                _err("New authorization key conflicts with existing session.")
                return False

        fingerprint = await _commit_active_session(index, account_dir, new_string, backup_existing=True)
        await _save_user_metadata(cfg, account_dir, me)
        _ok(f"New session committed for {me.first_name} (ID: {me.id}).")
        _info(f"New auth-key fingerprint: {fingerprint}")
        _info("The previous session was not remotely logged out; its pre-relogin recovery copy is stored locally.")
        await _setup_rotation_for_account(index, account_dir, new_string)
        return True
    except asyncio.TimeoutError:
        _err("Re-login timed out. The previous Active/Standby state was not cleared.")
        return False
    except Exception as exc:
        if type(exc).__name__ == "AuthKeyDuplicatedError":
            _err("AUTH_KEY_DUPLICATED while creating the replacement. The previous local session state was not intentionally cleared.")
        else:
            _err(f"Replacement login failed ({type(exc).__name__}): {str(exc)[:180]}")
        _LOGGER.exception("Replacement login failed for account %s", index)
        return False
    finally:
        await _disconnect_client(new_client, f"replacement client for account {index}")


async def _action_relogin_standard(index: int, account_dir: Path, cfg: dict[str, Any]) -> None:
    _warn(f"A new authorization will be created for account #{index}.")
    _info("The current Active/Standby data will not be deleted before the replacement is verified.")
    if not await _confirm_async("Continue with standard re-login?", default=False):
        _info("Re-login cancelled.")
        return

    # Create provisional lease for new authorization
    manager = get_connection_manager()
    account_config = _make_account_config(index, cfg, account_dir)
    lease_id = manager.create_provisional_lease(account_config)

    try:
        await _complete_new_auth(index, account_dir, cfg, provisional_lease_id=lease_id)
    finally:
        manager.release_lease(lease_id)


async def _action_relogin_full(index: int, account_dir: Path, cfg: dict[str, Any]) -> None:
    """Request a code through an empty temporary client and capture a new event.

    The currently stored Active session is connected only to receive the new
    official Telegram service message. The replacement login client is a
    separate empty StringSession; it never reuses the active authorization.
    """
    try:
        from telethon import events
        from telethon.sessions import StringSession
        from telethon.tl.functions.auth import SendCodeRequest
        from telethon.tl.types import CodeSettings
    except ImportError:
        _err("Telethon is not installed. Run: pip install -r requirements.txt")
        return

    try:
        current_string = await _get_session_string(account_dir, index)
        if not current_string:
            _err("No current Active session is available for automatic code retrieval. Use standard re-login instead.")
            return
    except Exception as exc:
        _err(f"Cannot load current Active session ({type(exc).__name__}).")
        return

    # Create provisional lease for new authorization
    manager = get_connection_manager()
    account_config = _make_account_config(index, cfg, account_dir)
    lease_id = manager.create_provisional_lease(account_config)

    active_client = None
    temp_client = None
    code_future: asyncio.Future[str] | None = None
    handler = None
    phone_code_hash = None
    code = None
    request_started: datetime | None = None

    try:
        active_client = _make_telegram_client(cfg, _string_session(current_string))
        await asyncio.wait_for(active_client.connect(), timeout=_CONNECT_TIMEOUT)
        if not await asyncio.wait_for(active_client.is_user_authorized(), timeout=_GET_ME_TIMEOUT):
            _err("Current Active session is not authorized; use standard re-login.")
            return
        me = await asyncio.wait_for(active_client.get_me(), timeout=_GET_ME_TIMEOUT)
        _ok(f"Current session ready for code retrieval (account ID: {me.id}).")

        loop = asyncio.get_running_loop()
        code_future = loop.create_future()
        code_pattern = re.compile(
            r"(?:login\s+code|code)\D{0,24}([0-9]{5,6})(?![0-9])",
            re.IGNORECASE | re.ASCII,
        )
        last_service_message_ids: dict[int, int] = {}
        for sender_id in (42777, 777000):
            try:
                peer = await active_client.get_entity(sender_id)
                latest = await active_client.get_messages(peer, limit=1)
                if latest:
                    last_service_message_ids[sender_id] = int(latest[0].id)
            except Exception as exc:
                _LOGGER.debug(
                    "Could not read the previous service-message ID for sender %s (%s)",
                    sender_id,
                    type(exc).__name__,
                )

        async def _capture_new_code(event: Any) -> None:
            if code_future is None or code_future.done() or request_started is None:
                return
            sender_id = getattr(event, "sender_id", None)
            if sender_id not in {42777, 777000}:
                return
            message = getattr(event, "message", None)
            message_id = getattr(message, "id", None)
            previous_id = last_service_message_ids.get(sender_id)
            if previous_id is not None and message_id is not None and int(message_id) <= previous_id:
                return
            message_date = getattr(message, "date", None)
            if message_date is not None:
                if message_date.tzinfo is None:
                    message_date = message_date.replace(tzinfo=timezone.utc)
                if message_date < request_started:
                    return
            text = getattr(event, "raw_text", None) or ""
            normalized_text = _normalize_digits(text)
            match = code_pattern.search(normalized_text)
            if match:
                code_future.set_result(match.group(1))

        handler = _capture_new_code
        active_client.add_event_handler(handler, events.NewMessage(from_users=(42777, 777000)))

        _info("Requesting a new code from Telegram using a fresh empty session...")
        # This is the replacement authorization, not the current Active key.
        # Keep this same client connected through sign-in so Telegram's
        # phone_code_hash remains in the same authorization context.
        temp_client = _make_telegram_client(cfg, StringSession())
        await asyncio.wait_for(temp_client.connect(), timeout=_CONNECT_TIMEOUT)
        request_started = datetime.now(timezone.utc)
        try:
            sent_code = await asyncio.wait_for(
                temp_client(SendCodeRequest(
                    phone_number=cfg["phone"],
                    api_id=cfg["api_id"],
                    api_hash=cfg["api_hash"],
                    settings=CodeSettings(allow_flashcall=False, current_number=False),
                )),
                timeout=_CODE_REQUEST_TIMEOUT,
            )
        except Exception as exc:
            if type(exc).__name__ in {"FloodWaitError", "FloodPremiumWaitError", "PhoneNumberFloodError"}:
                wait_seconds = int(getattr(exc, "seconds", 0) or 0)
                _err(f"Telegram rate-limited the full re-login code request ({wait_seconds}s). No existing session was changed; retry later.")
                return
            raise
        phone_code_hash = getattr(sent_code, "phone_code_hash", None)
        if not phone_code_hash:
            _err("Telegram did not return a phone_code_hash.")
            return
        _info("Waiting for the new service message. The code itself will not be printed.")
        try:
            code = await asyncio.wait_for(code_future, timeout=_CODE_RETRIEVAL_TIMEOUT)
            _ok("A new verification code was detected from an official Telegram service message.")
        except asyncio.TimeoutError:
            _warn("Automatic retrieval timed out. Enter the code manually if it arrived on another device.")
            code = await _ask_async("Verification code (input hidden)", secret=True)
            code = re.sub(r"\s+", "", _normalize_digits(code))
            if not code or not _is_ascii_digits(code) or not 4 <= len(code) <= 8:
                _err("Invalid code format; old session remains unchanged.")
                return

        # Hand the already-connected fresh-session client to the common sign-in
        # flow. It has a different auth key from active_client and is not
        # disconnected until sign-in, persistence, and cleanup finish.
        replacement_client = temp_client
        temp_client = None  # _complete_new_auth now owns its cleanup.
        await _complete_new_auth(
            index,
            account_dir,
            cfg,
            code=code,
            phone_code_hash=phone_code_hash,
            preconnected_client=replacement_client,
            provisional_lease_id=lease_id,
        )
    except asyncio.TimeoutError:
        _err("Full re-login timed out. The previous session was not cleared.")
    except Exception as exc:
        _err(f"Full re-login failed ({type(exc).__name__}): {str(exc)[:180]}")
        _LOGGER.exception("Full re-login failed for account %s", index)
        _info("No automatic fallback was started. Use Standard re-login explicitly if needed.")
    finally:
        if active_client is not None and handler is not None:
            try:
                active_client.remove_event_handler(handler)
            except Exception:
                pass
        if code_future is not None and not code_future.done():
            code_future.cancel()
        await _disconnect_client(temp_client, "temporary code-request client")
        await _disconnect_client(active_client, "old Active code-retrieval client")
        manager.release_lease(lease_id)


# ---------------------------------------------------------------------------
# Edit and remove account
# ---------------------------------------------------------------------------


async def _action_edit() -> None:
    _print_header("Edit Account")
    dirs = await _list_accounts(verbose=True)
    if not dirs:
        return
    index = _parse_account_index(_ask("Account number to edit"))
    if index is None:
        _err("Invalid account number.")
        return
    account_dir = ACCOUNTS_DIR / str(index)
    cfg = _read_cfg(account_dir)
    if cfg is None:
        _err("Account configuration is missing or invalid.")
        return

    two_fa = cfg.get("two_fa") if isinstance(cfg.get("two_fa"), dict) else {}
    print()
    _info("Current configuration:")
    print(f"    api_id   : {cfg.get('api_id', 'N/A')}")
    print("    api_hash : configured (hidden)")
    print(f"    phone    : {cfg.get('phone') or 'N/A'}")
    print(f"    label    : {cfg.get('label') or '(not set)'}")
    print(f"    2FA saved: {'yes' if (two_fa.get('password')) else 'no'}")
    status, _ = await _session_status(account_dir, cfg)
    print(f"    session  : {status}")
    print()
    print("  1  Edit API ID / API hash / phone / label")
    print("  2  Edit label only")
    print("  3  Set, replace, or remove saved 2FA password")
    print("  4  Cancel")
    choice = _ask("Choice", default="4")

    if choice == "4":
        _info("Edit cancelled.")
        return
    if choice == "3":
        await _edit_two_fa_password(index, account_dir, cfg)
        return
    if choice == "2":
        _info(f"Current label: {cfg.get('label') or '(not set)'}")
        raw = _ask("New label (type '-' to clear)", default=str(cfg.get("label") or ""))
        new_label = "" if raw == "-" else _validate_label(raw)
        if new_label == (cfg.get("label") or ""):
            _info("Label unchanged.")
            return
        backup = _backup_cfg(account_dir)
        if backup:
            _info(f"Redacted backup created: {backup.name}")
        updated = dict(cfg)
        if new_label:
            updated["label"] = new_label
        else:
            updated.pop("label", None)
        if _write_cfg(account_dir, updated):
            _ok("Label updated.")
        return
    if choice == "1":
        known = _collect_info(index, existing=cfg)
        if known is None:
            return
        changed = any(known.get(key) != cfg.get(key) for key in ("api_id", "api_hash", "phone", "label"))
        if not changed:
            _info("No changes detected.")
            return
        credentials_changed = (
            known["api_id"] != cfg.get("api_id") or known["api_hash"] != cfg.get("api_hash")
        )
        backup = _backup_cfg(account_dir)
        if backup:
            _info(f"Redacted backup created: {backup.name}")
        updated = dict(cfg)
        for key in ("api_id", "api_hash", "phone"):
            updated[key] = known[key]
        if known.get("label"):
            updated["label"] = known["label"]
        else:
            updated.pop("label", None)
        if _write_cfg(account_dir, updated):
            _ok(f"Account #{index} updated.")
            if credentials_changed:
                _warn("API credentials changed. Existing Session data was preserved; verify it before relying on it.")
        return
    _err("Unknown edit option.")


async def _edit_two_fa_password(index: int, account_dir: Path, cfg: dict[str, Any]) -> None:
    two_fa = cfg.get("two_fa") if isinstance(cfg.get("two_fa"), dict) else {}
    current_exists = bool(two_fa.get("password"))
    _info(f"A reusable 2FA password is currently {'configured' if current_exists else 'not configured'}.")
    print("  1  Set / replace saved 2FA password")
    print("  2  Remove saved 2FA password")
    print("  3  Cancel")
    choice = _ask("Choice", default="3")
    if choice == "3":
        return
    updated = dict(cfg)
    updated_two_fa = dict(two_fa)
    if choice == "2":
        if not current_exists:
            _info("No saved 2FA password exists.")
            return
        if not _confirm("Remove the saved 2FA password?", default=False):
            return
        updated_two_fa.pop("password", None)
        if updated_two_fa:
            updated["two_fa"] = updated_two_fa
        else:
            updated.pop("two_fa", None)
    elif choice == "1":
        _warn("Compatibility note: current SessionRotator reads this value from account.json as plaintext.")
        _warn("The input is masked and it is not shown again, but the stored value is not encrypted by this CLI.")
        if not _confirm("Store this password in account.json for automated standby creation?", default=False):
            _info("Password was not stored.")
            return
        password = await _ask_async("2FA password (input hidden)", secret=True)
        if not password:
            _err("Password cannot be empty.")
            return
        confirm = await _ask_async("Confirm 2FA password (input hidden)", secret=True)
        if password != confirm:
            _err("Passwords do not match.")
            return
        updated_two_fa["password"] = password
        updated["two_fa"] = updated_two_fa  # preserve user_id and other metadata
    else:
        _err("Unknown option.")
        return

    backup = _backup_cfg(account_dir)
    if backup:
        _info(f"Redacted backup created: {backup.name}")
    if _write_cfg(account_dir, updated):
        _ok("2FA configuration updated.")


async def _action_remove() -> None:
    """Move account data into a local trash folder; does not remotely log out."""
    _print_header("Remove Account")
    dirs = await _list_accounts(verbose=True)
    if not dirs:
        return
    index = _parse_account_index(_ask("Account number to remove"))
    if index is None:
        _err("Invalid account number.")
        return
    account_dir = ACCOUNTS_DIR / str(index)
    if not account_dir.is_dir():
        _err(f"Account #{index} does not exist.")
        return
    cfg = _read_cfg(account_dir)
    label = _format_label((cfg or {}).get("label"), (cfg or {}).get("phone"))
    _warn(f"Account #{index} ({label}) will be moved to local trash.")
    _warn("This removes it from the account list but does NOT log the authorization out of Telegram.")
    _warn("The recovery folder contains session credentials and must be kept private.")
    if _ask(f"Type {index} to confirm") != str(index):
        _info("Removal cancelled.")
        return

    try:
        from Userbot.config.models import Paths
        settings_dir = Paths.from_base(BASE_DIR).settings / str(index)
        trash_root = ACCOUNTS_DIR / ".trash"
        trash_root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
        target = trash_root / f"account_{index}_{stamp}"
        target.mkdir()
        _restrict_file_permissions(target)
        moved_account = False
        try:
            os.replace(account_dir, target / "account_data")
            moved_account = True
            if settings_dir.exists():
                os.replace(settings_dir, target / "settings")
        except Exception:
            if moved_account and (target / "account_data").exists() and not account_dir.exists():
                os.replace(target / "account_data", account_dir)
            raise
        _ok(f"Account #{index} moved to {target.relative_to(BASE_DIR)}.")
        _info("The numeric account index is never reused; local Telegram credentials remain in trash until you delete that folder.")
    except Exception as exc:
        _err(f"Could not safely remove account #{index} ({type(exc).__name__}): {exc}")
        _LOGGER.exception("Account removal failed for account %s", index)


# ---------------------------------------------------------------------------
# Verify and failover
# ---------------------------------------------------------------------------


async def _action_force_failover(index: int, account_dir: Path, cfg: dict[str, Any]) -> None:
    _print_header(f"Force Failover - Account #{index}")
    if not await _confirm_async("Promote the stored Standby session to Active?", default=False):
        _info("Failover cancelled.")
        return
    try:
        store, doc = await _load_store_strict(account_dir, index)
        if not doc or not doc.active or not doc.standby or not doc.standby.string:
            _err("Both Active and Standby records are required for failover.")
            return
        active_fp = _fingerprint_session(_string_session(doc.active.string))
        standby_fp = _fingerprint_session(_string_session(doc.standby.string))
        if active_fp == standby_fp:
            _err("Active and Standby use the same authorization key. Failover is blocked.")
            return

        # Use ConnectionManager for standby verification
        manager = get_connection_manager()
        connection_settings = load_connection_settings(Paths.from_base(BASE_DIR))
        account_config = _make_account_config(index, cfg, account_dir)
        expected_user_id = account_config.two_fa.user_id if account_config.two_fa.user_id else None

        _info("Rechecking Standby immediately before role promotion...")
        is_healthy, probed_fp = await manager.probe_standby(
            account_config,
            connection_settings,
            doc.standby.string,
            active_fingerprint=active_fp,
            expected_user_id=expected_user_id,
        )
        if not is_healthy or probed_fp != standby_fp:
            _err(f"Standby verification failed; roles were not changed: fingerprint mismatch or session invalid")
            return

        new_doc = await store.swap_roles(reason="MANUAL_FAILOVER")
        if not new_doc.active or not new_doc.active.string:
            _err("SessionStore did not return a promoted Active session.")
            return
        _ok(f"Standby promoted (slot {new_doc.active.slot}).")
        _info("The main Userbot is not running while this CLI owns the process lock. Restart it to connect with the promoted Active session.")
        _info("The main application's SessionRotator will replenish Standby during startup when possible.")
    except Exception as exc:
        _err(f"Failover failed ({type(exc).__name__}): {str(exc)[:180]}")
        _LOGGER.exception("Manual failover failed for account %s", index)


async def _action_verify() -> None:
    _print_header("Verify Session")
    dirs = await _list_accounts(verbose=True)
    if not dirs:
        return
    index = _parse_account_index(_ask("Account number to verify"))
    if index is None:
        _err("Invalid account number.")
        return
    account_dir = ACCOUNTS_DIR / str(index)
    cfg = _read_cfg(account_dir)
    if cfg is None:
        _err("Account configuration is missing or invalid.")
        return

    _warn("Verification opens Telegram connections. The same authorization must not be used by another device or installation at the same time.")
    try:
        store, doc = await _load_store_strict(account_dir, index)
    except Exception as exc:
        _err(f"Cannot safely read sessions.json ({type(exc).__name__}): {exc}")
        return

    manager = get_connection_manager()
    connection_settings = load_connection_settings(Paths.from_base(BASE_DIR))
    account_config = _make_account_config(index, cfg, account_dir)
    expected_user_id = account_config.two_fa.user_id if account_config.two_fa.user_id else None

    active_valid = False
    active_info = None
    active_error = None
    active_fp = None
    active_user_id = None

    if doc and doc.active and doc.active.string:
        # Active session from sessions.json - use direct probe (temp connection)
        # run_active_health_check only works on already-registered clients in the manager's registry
        raw = doc.active.string
        active_fp = fingerprint_from_string_session(raw)
        if active_fp:
            _info(f"Verifying Active session for account #{index}...")
            active_valid, active_info, active_error, _, active_user_id = await _probe_session(cfg, _string_session(raw))
        else:
            active_error = "Active session string does not contain valid authorization key."
    elif _has_file_session(account_dir):
        # Legacy file session - use direct probe
        _info(f"Verifying legacy file session for account #{index}...")
        active_valid, active_info, active_error, active_fp, active_user_id = await _probe_session(cfg, str(account_dir / "session"))
    else:
        _err("No Active session is stored. Use Re-login to create one.")
        return

    standby_valid = False
    standby_info = None
    standby_error = None
    standby_fp = None
    standby_user_id = None
    has_standby = bool(doc and doc.standby and doc.standby.string)

    if has_standby:
        try:
            standby_session = _string_session(doc.standby.string)
            standby_fp = _fingerprint_session(standby_session)
        except Exception as exc:
            standby_error = f"Stored Standby StringSession is malformed ({type(exc).__name__})."
        else:
            if active_fp and standby_fp == active_fp:
                standby_error = "Standby uses the same authorization key as Active; not connected."
            else:
                _info("Verifying the separate cold Standby session...")
                is_healthy, probed_fp = await manager.probe_standby(
                    account_config,
                    connection_settings,
                    doc.standby.string,
                    active_fingerprint=active_fp or "",
                    expected_user_id=expected_user_id,
                )
                if not is_healthy:
                    standby_error = "Standby verification failed."
                else:
                    standby_valid = True
                    # Get user info
                    client = _make_telegram_client(cfg, standby_session)
                    try:
                        await asyncio.wait_for(client.connect(), timeout=_CONNECT_TIMEOUT)
                        me = await asyncio.wait_for(client.get_me(), timeout=_GET_ME_TIMEOUT)
                        standby_info = f"{getattr(me, 'first_name', '') or 'Telegram user'} (ID: {me.id})"
                        username = getattr(me, "username", None)
                        if username:
                            standby_info += f", @{username}"
                        standby_user_id = int(me.id)
                    finally:
                        await _disconnect_client(client, "verification client")

                    # Cross-check fingerprints and user IDs
                    if standby_valid and probed_fp != standby_fp:
                        standby_valid = False
                        standby_error = "Standby authorization fingerprint mismatch."
                    if standby_valid and expected_user_id and standby_user_id is not None and int(expected_user_id) != standby_user_id:
                        standby_valid = False
                        standby_error = "Standby belongs to a different Telegram account."
                    if standby_valid and active_valid and active_user_id is not None and standby_user_id is not None and active_user_id != standby_user_id:
                        standby_valid = False
                        standby_error = "Active and Standby belong to different Telegram accounts."
    else:
        _warn("No Standby session is stored.")

    print()
    _sep("=")
    print(f"{C.BOLD}Verification Results - Account #{index}{C.RESET}")
    _sep("=")
    if active_valid:
        _ok(f"ACTIVE: {active_info}")
        if doc and doc.active:
            _info(f"  Slot: {doc.active.slot}; status metadata: {doc.active.status}")
    else:
        _err(f"ACTIVE: FAILED - {active_error or 'unknown error'}")

    if has_standby:
        if standby_valid:
            _ok(f"STANDBY: {standby_info}")
            _info(f"  Slot: {doc.standby.slot}; status metadata: {doc.standby.status}")
        else:
            _err(f"STANDBY: FAILED - {standby_error or 'unknown error'}")
    else:
        _warn("STANDBY: not configured")
    _sep("=")

    if active_valid and standby_valid:
        _ok("Active and Standby are both independently authorized.")
    elif active_valid:
        _info("Active is healthy. Standby provisioning is handled by the main application's startup SessionRotator.")
    elif standby_valid:
        _warn("Active failed while Standby is healthy.")
        print("  F  Promote Standby to Active")
        print("  R  Re-login and create a new authorization")
        print("  Enter  Return")
        action = _ask("Action", default="").strip().lower()
        if action == "f":
            await _action_force_failover(index, account_dir, cfg)
        elif action == "r":
            await _action_relogin_standard(index, account_dir, cfg)
    else:
        _err("No verified session is available. Preserve existing files and use Re-login only after confirming the old session is not active elsewhere.")


# ---------------------------------------------------------------------------
# Main menu
# ---------------------------------------------------------------------------


async def _main() -> None:
    _load_environment()
    _load_timeouts()
    _print_header(f"TeleWeave Account Manager v{__version__}")
    _info("Exclusive local process lock is held. Stop this CLI before starting the main Userbot.")
    _info("The lock only coordinates this installation; it cannot detect another device or copied installation.")

    actions = {
        "1": _action_add,
        "2": _action_relogin,
        "3": _action_edit,
        "4": _action_remove,
        "5": _list_accounts,
        "6": _action_verify,
    }
    while True:
        print("  Options:")
        print("    1  Add new account (full login or StringSession import)")
        print("    2  Re-login / replace Active session")
        print("    3  Edit account details and 2FA configuration")
        print("    4  Remove account (move local files to trash)")
        print("    5  List accounts")
        print("    6  Verify Active and Standby sessions")
        print("    7  Exit")
        print()
        try:
            choice = input(f"{C.BOLD}  Your choice [1-7]: {C.RESET}").strip()
        except (KeyboardInterrupt, EOFError):
            print()
            _info("Goodbye.")
            return
        if choice in {"7", "q", "Q"}:
            _info("Goodbye.")
            return
        action = actions.get(choice)
        if action is None:
            _err("Unknown option; enter 1 through 7.")
            continue
        try:
            await action()
        except (KeyboardInterrupt, EOFError):
            print()
            _warn("Operation cancelled. Any previously committed session remains in place.")
        except Exception as exc:
            _err(f"Operation failed ({type(exc).__name__}): {str(exc)[:180]}")
            _LOGGER.exception("Account Manager action %s failed", choice)
        finally:
            _cleanup_empty_account_dirs()
        print()


def main() -> None:
    _enable_windows_ansi()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass

    _setup_logging()

    try:
        _acquire_process_lock()
    except AccountBusyError as exc:
        _err(str(exc))
        _warn("Close the running TeleWeave process before launching Account Manager.")
        raise SystemExit(2)
    except Exception as exc:
        _err(f"Could not acquire the TeleWeave process lock ({type(exc).__name__}): {exc}")
        _warn("Failing closed: Account Manager will not open Telegram sessions without the shared process lock.")
        raise SystemExit(2)

    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        print(f"\n{C.YELLOW}  Interrupted.{C.RESET}\n")
    finally:
        _release_process_lock()


if __name__ == "__main__":
    main()