"""
Userbot/config/loader.py
════════════════════════════════════════════════════════════════
Configuration *loading* — all file/environment I/O. Nothing runs on
import; the composition root calls these functions explicitly.

Changes vs. the previous revision (see the review for details):
- discover_accounts() is split into small single-purpose helpers.
- sessions.json is written atomically (owner-only) instead of the
  old open("w") / json.dump(path) calls (the latter never worked).
- An invalid sessions.json is renamed to `sessions.json.invalid`
  instead of being deleted.
- Malformed account.json values degrade per-account instead of
  crashing the whole startup.
- load_settings() derives the env-var list from `Settings` itself.
- "No accounts" raises ConfigError (a SystemExit subclass, so the
  process still exits with the same message unless you catch it).
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import fields
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from Userbot.config.env import env_bool, env_float, env_int, env_str, load_dotenv
from Userbot.config.models import (
    CONNECTION_MODES,
    VALID_LOG_LEVELS,
    AccountConfig,
    ConnectionSettings,
    Paths,
    RotationSettings,
    Settings,
    TwoFaConfig,
)
from Userbot.helpers.utils import write_json_file_atomic

#: File (under paths.data) holding the system-wide connection config.
CONNECTION_FILE: str = "connection.json"

_SESSIONS_FILE = "sessions.json"
_ACCOUNT_DIR_RE = re.compile(r"[0-9]+")  # ASCII only: "²".isdigit() is True but int("²") raises


class ConfigError(SystemExit):
    """
    Fatal configuration problem. Subclasses SystemExit so the process exits
    with the message exactly like the old `sys.exit(msg)`, while tests and
    tooling can catch it explicitly.
    """


# ── Small helpers ─────────────────────────────────────────────────────────────

def _warn(idx: int, message: str) -> None:
    print(f"[CONFIG] #{idx}: {message}", file=sys.stderr)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _as_str(value: Any) -> str:
    """str(value).strip(), but None → "" (not the string "None")."""
    return "" if value is None else str(value).strip()


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (ValueError, TypeError):
        return default


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (ValueError, TypeError):
        return default


@lru_cache(maxsize=1)
def _string_session_cls() -> type:
    # Telethon is slow to import (noticeably so on phones/Termux); import it
    # once, lazily, and only when a session string actually needs checking.
    from telethon.sessions import StringSession
    return StringSession


def _validate_string_session(session_str: str) -> bool:
    """
    True if *session_str* is a non-empty, well-formed Telethon StringSession.
    (Format check only — it does not prove the session is still authorised.)
    """
    if not session_str:
        return False
    try:
        _string_session_cls()(session_str)
    except (ValueError, TypeError):
        return False
    return True


# ── Settings ──────────────────────────────────────────────────────────────────

# Fields not taken from the environment.
_FIXED_SETTINGS: dict[str, Any] = {"log_level": "DEBUG"}  # file sinks always DEBUG

# Field names containing these must be > 0 (0 would mean a busy loop / instant timeout).
_POSITIVE_HINTS = ("interval", "timeout", "backoff")


def load_settings(env_file: Path | None = None) -> Settings:
    """
    Load a `.env` file (if given) into the environment, then build `Settings`.

    Each field is read from the env var named after it in UPPER CASE, typed
    from its default. Invalid/negative values fall back to the default.
    `log_level` is hardcoded to DEBUG; only TERMINAL_LOG_LEVEL is configurable.
    """
    if env_file is not None:
        load_dotenv(env_file)

    values: dict[str, Any] = dict(_FIXED_SETTINGS)
    for f in fields(Settings):
        if f.name in _FIXED_SETTINGS:
            continue
        key, default = f.name.upper(), f.default
        kind = type(default)
        if kind is bool:
            values[f.name] = env_bool(key, default)
        elif kind is int:
            values[f.name] = env_int(key, default, min_value=0)
        elif kind is float:
            positive = any(h in f.name for h in _POSITIVE_HINTS)
            values[f.name] = env_float(key, default, min_value=0.001 if positive else 0.0)
        else:
            values[f.name] = env_str(key, default)

    level = str(values["terminal_log_level"]).upper()
    if level not in VALID_LOG_LEVELS:
        print(
            f"[CONFIG] TERMINAL_LOG_LEVEL={level!r} is not valid "
            f"(use one of {', '.join(sorted(VALID_LOG_LEVELS))}) — using INFO.",
            file=sys.stderr,
        )
        level = "INFO"
    values["terminal_log_level"] = level

    return Settings(**values)


# ── Sessions (sessions.json) ──────────────────────────────────────────────────

def _new_sessions_document(session_str: str) -> dict[str, Any]:
    now = _utc_now_iso()
    return {
        "schema": 1,
        "active": {
            "slot": "A",
            "string": session_str,
            "created_at": now,
            "status": "healthy",
            "last_probe_ok": now,
        },
        "standby": None,
        "rotation_count": 0,
        "last_rotation": now,
        "breaker": {
            "state": "closed",
            "open_until": None,
            "failures": 0,
            "creations_24h": [],
        },
    }


def _write_sessions(path: Path, data: dict[str, Any]) -> Exception | None:
    """Atomic, owner-only (0o600, the helper's default) write. Returns the exception or None."""
    return write_json_file_atomic(path, data, indent=2, tmp_suffix=".json.tmp")


def _entry_string(entry: Any) -> str:
    """The "string" of an active/standby entry, or "" if the entry is malformed."""
    if isinstance(entry, dict):
        value = entry.get("string")
        if isinstance(value, str):
            return value.strip()
    return ""


def _migrate_legacy_session(idx: int, legacy_file: Path, sessions_file: Path) -> str:
    """
    Turn a legacy `session` text file into sessions.json.
    Returns the valid session string ("" if none). The string is returned
    even if persisting fails, so the account still starts.
    """
    try:
        legacy = legacy_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        _warn(idx, f"error reading legacy session file — {exc}")
        return ""

    if not _validate_string_session(legacy):
        _warn(idx, "legacy session file invalid, will create fresh session")
        return ""

    _warn(idx, "migrating legacy session file to sessions.json")
    err = _write_sessions(sessions_file, _new_sessions_document(legacy))
    if err is None:
        _warn(idx, "migration complete — standby creation will be scheduled")
    else:
        _warn(idx, f"failed to write sessions.json after migration — {err}")
    return legacy


def _resolve_session_string(idx: int, folder: Path) -> str:
    """
    Return the session string to use for this account ("" → fresh login).

    sessions.json is the single source of truth:
      * valid active            → use it (drop an invalid standby)
      * invalid active + valid standby → promote the standby
      * both invalid            → set the file aside as sessions.json.invalid
    """
    sessions_file = folder / _SESSIONS_FILE
    legacy_file = folder / "session"

    if not sessions_file.exists():
        if legacy_file.is_file():
            return _migrate_legacy_session(idx, legacy_file, sessions_file)
        return ""

    try:
        data = json.loads(sessions_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        _warn(idx, f"error reading sessions.json — {exc}")
        return ""
    if not isinstance(data, dict):
        _warn(idx, "error reading sessions.json — expected a JSON object")
        return ""

    active_str = _entry_string(data.get("active"))
    standby_str = _entry_string(data.get("standby"))

    if _validate_string_session(active_str):
        if standby_str and not _validate_string_session(standby_str):
            data["standby"] = None  # drop the broken standby
            _write_sessions(sessions_file, data)
        return active_str

    if _validate_string_session(standby_str):
        now = _utc_now_iso()
        standby = data["standby"] if isinstance(data.get("standby"), dict) else {}
        data["active"] = {
            "slot": standby.get("slot", "B"),
            "string": standby_str,
            "created_at": standby.get("created_at", now),
            "status": "healthy",
            "last_probe_ok": now,
        }
        data["standby"] = None
        err = _write_sessions(sessions_file, data)
        if err is None:
            _warn(idx, "active session invalid, promoted standby to active")
        else:
            _warn(idx, f"promoted standby in memory but could not save sessions.json — {err}")
        return standby_str

    if active_str or standby_str:
        backup = sessions_file.with_name(_SESSIONS_FILE + ".invalid")
        try:
            sessions_file.replace(backup)
            _warn(idx, f"both active and standby sessions invalid — moved sessions.json to {backup.name}")
        except OSError as exc:
            _warn(idx, f"both sessions invalid and sessions.json could not be moved — {exc}")
    return ""


# ── Accounts ──────────────────────────────────────────────────────────────────

def _parse_rotation(raw: Any, fallback: RotationSettings) -> RotationSettings:
    """Per-account rotation overrides; any bad/missing value uses *fallback*."""
    if not isinstance(raw, dict):
        return fallback

    max_creations = _as_int(raw.get("max_creations_per_24h"), fallback.max_creations_per_24h)
    if max_creations < 0:
        max_creations = fallback.max_creations_per_24h
    code_timeout = _as_float(raw.get("code_timeout_s"), fallback.code_timeout_s)
    if not code_timeout > 0:  # also rejects NaN
        code_timeout = fallback.code_timeout_s

    return RotationSettings(
        max_creations_per_24h=max_creations,
        probe_interval_s=_as_int(raw.get("probe_interval_s"), fallback.probe_interval_s),
        code_timeout_s=code_timeout,
    )


def _parse_two_fa(raw: Any) -> TwoFaConfig:
    if isinstance(raw, dict):
        return TwoFaConfig(
            password=_as_str(raw.get("password")),
            user_id=_as_int(raw.get("user_id")),
        )
    if isinstance(raw, str):  # old format: bare password string
        return TwoFaConfig(password=raw.strip())
    return TwoFaConfig()


def _load_account(
    idx: int, folder: Path, paths: Paths, rotation_defaults: RotationSettings
) -> AccountConfig | None:
    """Build one AccountConfig, or warn and return None if the folder is unusable."""
    cfg_file = folder / "account.json"
    if not cfg_file.exists():
        _warn(idx, "missing account.json — skipped.")
        return None

    try:
        raw = json.loads(cfg_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        _warn(idx, f"cannot read account.json — {exc}")
        return None
    if not isinstance(raw, dict):
        _warn(idx, "cannot read account.json — expected a JSON object")
        return None

    api_id = _as_int(raw.get("api_id"))
    api_hash = _as_str(raw.get("api_hash"))
    if not api_id or not api_hash:
        _warn(idx, "missing api_id or api_hash — skipped.")
        return None

    try:
        session_string = _resolve_session_string(idx, folder)
    except Exception as exc:  # e.g. Telethon missing — never block other accounts
        _warn(idx, f"error resolving session — {exc}")
        session_string = ""

    return AccountConfig(
        index=idx,
        account_dir=folder,
        session_path=str(folder / "session"),
        api_id=api_id,
        api_hash=api_hash,
        phone=_as_str(raw.get("phone")),
        log_file=str(paths.logs / f"account{idx}.log"),
        settings_dir=paths.settings / f"account{idx}",
        session_string=session_string,
        rotation=_parse_rotation(raw.get("rotation"), rotation_defaults),
        two_fa=_parse_two_fa(raw.get("two_fa")),
    )


def discover_accounts(paths: Paths, settings: Settings | None = None) -> list[AccountConfig]:
    """
    Scan `accounts/` and return one `AccountConfig` per valid numbered folder.

    *settings* (optional) supplies the default rotation limits
    (SESSION_MAX_CREATIONS_24H / SESSION_CODE_TIMEOUT) that an account's own
    "rotation" section may override. Omitted → built-in defaults (2 / 90).

    Raises ConfigError (exits the process) if there are no account folders
    or none of them is valid.
    """
    paths.accounts.mkdir(parents=True, exist_ok=True)

    folders = sorted(
        (p for p in paths.accounts.iterdir() if p.is_dir() and _ACCOUNT_DIR_RE.fullmatch(p.name)),
        key=lambda p: int(p.name),
    )
    if not folders:
        raise ConfigError(
            "\n[CONFIG] No account folders found in accounts/.\n"
            "         Run:  python add_account.py\n"
        )

    rotation_defaults = (
        RotationSettings(
            max_creations_per_24h=settings.session_max_creations_24h,
            code_timeout_s=settings.session_code_timeout,
        )
        if settings is not None
        else RotationSettings()
    )

    accounts: list[AccountConfig] = []
    seen: set[int] = set()
    for folder in folders:
        idx = int(folder.name)
        if idx in seen:  # e.g. both "1" and "01" exist
            _warn(idx, f"duplicate account folder {folder.name!r} — skipped.")
            continue
        seen.add(idx)

        account = _load_account(idx, folder, paths, rotation_defaults)
        if account is not None:
            accounts.append(account)

    if not accounts:
        raise ConfigError(
            "\n[CONFIG] No valid accounts found.\n"
            "         Check your account.json files.\n"
        )
    return accounts


# ── Connection settings ───────────────────────────────────────────────────────

def _normalize_domain(value: Any) -> str:
    """'https://Worker.Example.dev/path' → 'worker.example.dev'."""
    domain = _as_str(value).lower()
    if "://" in domain:
        domain = domain.split("://", 1)[1]
    return domain.split("/", 1)[0].strip()


def load_connection_settings(paths: Paths) -> ConnectionSettings:
    """
    Load `data/connection.json`. Every failure mode (missing/unreadable file,
    bad JSON, bad fields) degrades to `ConnectionSettings.direct_default()`.
    Never prints, raises, or exits.

    Schema (all keys optional; unknown keys ignored):

        {
          "mode": "direct" | "socks5" | "cf",
          "socks5": {"host": str, "port": int, "username": str, "password": str},
          "cf":    {"worker_domain": str}
        }
    """
    try:
        raw = json.loads((paths.data / CONNECTION_FILE).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return ConnectionSettings.direct_default()
    if not isinstance(raw, dict):
        return ConnectionSettings.direct_default()

    mode = _as_str(raw.get("mode") or "direct").lower()
    if mode not in CONNECTION_MODES:
        return ConnectionSettings.direct_default()

    socks = raw.get("socks5")
    socks = socks if isinstance(socks, dict) else {}
    cf = raw.get("cf")
    cf = cf if isinstance(cf, dict) else {}

    port = _as_int(socks.get("port"), 1080)
    if not (1 <= port <= 65535):
        port = 1080

    return ConnectionSettings(
        mode=mode,
        socks_host=_as_str(socks.get("host")),
        socks_port=port,
        socks_user=_as_str(socks.get("username")),
        socks_pass=str(socks.get("password") or ""),
        cf_worker_domain=_normalize_domain(cf.get("worker_domain")),
    )


def save_connection_settings(paths: Paths, settings: ConnectionSettings) -> Exception | None:
    """
    Atomically write *settings* to `data/connection.json` (owner-only 0o600 via
    write_json_file_atomic — it may hold a proxy password). Returns the
    exception on failure, else None.
    """
    data = {
        "mode": settings.mode,
        "socks5": {
            "host": settings.socks_host,
            "port": settings.socks_port,
            "username": settings.socks_user,
            "password": settings.socks_pass,
        },
        "cf": {"worker_domain": settings.cf_worker_domain},
    }

    try:
        paths.data.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return exc
    return write_json_file_atomic(
        paths.data / CONNECTION_FILE, data, indent=2, tmp_suffix=".json.tmp"
    )


__all__ = [
    "ConfigError",
    "load_settings",
    "discover_accounts",
    "load_connection_settings",
    "save_connection_settings",
    "CONNECTION_FILE",
]
