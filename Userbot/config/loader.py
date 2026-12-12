"""
Userbot/config/loader.py
════════════════════════════════════════════════════════════════
Configuration *loading* — all the file/environment I/O that used to
run implicitly at import time in the old config.py (including a
bare `sys.exit()` if no accounts were found — which made the module
nearly impossible to import for testing or tooling purposes).

Nothing in this file runs on import. The composition root
(app/composition_root.py) calls these functions explicitly, in a
known order, during startup. Behaviour — including every validation
rule, every error message, and every exit path — is unchanged from
the original config.py.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from Userbot.config.env import env_int, env_str, env_float, _env_bool, load_dotenv
from Userbot.config.models import (
    AccountConfig,
    ConnectionSettings,
    Paths,
    RotationSettings,
    Settings,
    TwoFaConfig,
)
from Userbot.helpers.utils import write_json_file_atomic


def _validate_string_session(session_str: str) -> bool:
    """
    Validate that a string can be used as a Telethon StringSession.
    Returns True if valid and non-empty, False if empty or invalid format.
    Empty string creates a fresh session but is NOT a valid existing session.
    """
    if not session_str:
        return False  # Empty string is NOT a valid session (creates fresh)
    try:
        from telethon.sessions import StringSession
        StringSession(session_str)
        return True
    except (ValueError, TypeError):
        return False


def load_settings(env_file: Path | None = None) -> Settings:
    """
    Load a `.env` file (if given) into the process environment, then build
    a `Settings` instance from environment variables.

    Note: BACKOFF_START and BACKOFF_MAX were removed in v3.2.12 as they
    were never consumed by core/reconnector.py.
    """
    if env_file is not None:
        load_dotenv(env_file)

    return Settings(
        history_limit=env_int("HISTORY_LIMIT", 2000),
        log_level=env_str("LOG_LEVEL", "DEBUG").upper(),
        terminal_log_level=env_str("TERMINAL_LOG_LEVEL", "INFO").upper(),
        fast_reconnect_enabled=_env_bool("FAST_RECONNECT_ENABLED", True),
        fast_reconnect_healthy_interval=env_float("FAST_RECONNECT_HEALTHY_INTERVAL", 30.0),
        fast_reconnect_probe_interval=env_float("FAST_RECONNECT_PROBE_INTERVAL", 3.0),
        fast_reconnect_min_degraded_interval=env_float("FAST_RECONNECT_MIN_DEGRADED_INTERVAL", 5.0),
        fast_reconnect_cf_healthy_interval=env_float("FAST_RECONNECT_CF_HEALTHY_INTERVAL", 10.0),
        fast_reconnect_cf_min_degraded_interval=env_float("FAST_RECONNECT_CF_MIN_DEGRADED_INTERVAL", 3.0),
        auth_failure_backoff_start=env_float("AUTH_FAILURE_BACKOFF_START", 600.0),
        auth_failure_backoff_max=env_float("AUTH_FAILURE_BACKOFF_MAX", 1800.0),
        notifier_enabled=_env_bool("NOTIFIER_ENABLED", False),
        notifier_bot_token=env_str("NOTIFIER_BOT_TOKEN", ""),
        notifier_chat_id=env_str("NOTIFIER_CHAT_ID", ""),
        health_endpoint_enabled=_env_bool("HEALTH_ENDPOINT_ENABLED", False),
        health_endpoint_port=env_int("HEALTH_ENDPOINT_PORT", 8080),
        ws_keepalive_interval=env_float("WS_KEEPALIVE_INTERVAL", 15.0),
        ws_keepalive_interval_cf=env_float("WS_KEEPALIVE_INTERVAL_CF", 10.0),
        session_max_creations_24h=env_int("SESSION_MAX_CREATIONS_24H", 2),
        session_code_timeout=env_float("SESSION_CODE_TIMEOUT", 90.0),
        login_connect_timeout=env_float("LOGIN_CONNECT_TIMEOUT", 30.0),
        login_code_timeout=env_float("LOGIN_CODE_TIMEOUT", 30.0),
        login_signin_timeout=env_float("LOGIN_SIGNIN_TIMEOUT", 30.0),
        login_get_me_timeout=env_float("LOGIN_GET_ME_TIMEOUT", 10.0),
        login_max_retries=env_int("LOGIN_MAX_RETRIES", 5),
        telegram_flood_sleep_threshold=env_float("TELEGRAM_FLOOD_SLEEP_THRESHOLD", 0.5),
        telegram_request_retries=env_int("TELEGRAM_REQUEST_RETRIES", 3),
        telegram_retry_delay=env_float("TELEGRAM_RETRY_DELAY", 1.0),
        telegram_request_timeout=env_float("TELEGRAM_REQUEST_TIMEOUT", 15.0),
        telegram_device_model=env_str("TELEGRAM_DEVICE_MODEL", "Userbot"),
    )


def discover_accounts(paths: Paths) -> list[AccountConfig]:
    """
    Scan `accounts/` and return one `AccountConfig` per valid sub-folder.

    Exits the process with a descriptive error if no account folders exist,
    or if none of them contain a valid account.json — identical behaviour
    (including exact message text) to the original config.py.
    """
    paths.accounts.mkdir(exist_ok=True)

    folders: list[Path] = sorted(
        (p for p in paths.accounts.iterdir() if p.is_dir() and p.name.isdigit()),
        key=lambda p: int(p.name),
    )

    if not folders:
        sys.exit(
            "\n[CONFIG] No account folders found in accounts/.\n"
            "         Run:  python add_account.py\n"
        )

    accounts: list[AccountConfig] = []

    for folder in folders:
        idx = int(folder.name)
        cfg_file = folder / "account.json"

        if not cfg_file.exists():
            print(f"[CONFIG] #{idx}: missing account.json — skipped.", file=sys.stderr)
            continue

        try:
            raw: dict = json.loads(cfg_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            print(f"[CONFIG] #{idx}: cannot read account.json — {exc}", file=sys.stderr)
            continue

        try:
            api_id = int(raw.get("api_id", 0))
        except (ValueError, TypeError):
            api_id = 0

        api_hash: str = str(raw.get("api_hash", "")).strip()

        if not api_id or not api_hash:
            print(f"[CONFIG] #{idx}: missing api_id or api_hash — skipped.", file=sys.stderr)
            continue

        # Load session_string from sessions.json (single source of truth)
        # account.json no longer stores session_string
        session_string: str = ""
        sessions_file = folder / "sessions.json"

        # Auto-migration for old accounts (v3.2.15+): migrate legacy 'session' file to sessions.json
        legacy_session_file = folder / "session"
        if not sessions_file.exists() and legacy_session_file.exists():
            try:
                legacy_session_str = legacy_session_file.read_text(encoding="utf-8").strip()
                if _validate_string_session(legacy_session_str):
                    print(f"[CONFIG] #{idx}: migrating legacy session file to sessions.json", file=sys.stderr)
                    # Create initial sessions.json with the legacy session as active
                    from datetime import datetime, timezone
                    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                    sessions_data = {
                        "schema": 1,
                        "active": {
                            "slot": "A",
                            "string": legacy_session_str,
                            "created_at": now_iso,
                            "status": "healthy",
                            "last_probe_ok": now_iso,
                        },
                        "standby": None,
                        "rotation_count": 0,
                        "last_rotation": now_iso,
                        "breaker": {
                            "state": "closed",
                            "open_until": None,
                            "failures": 0,
                            "creations_24h": [],
                        },
                    }
                    try:
                        with sessions_file.open("w", encoding="utf-8") as f:
                            import json as json_lib
                            json_lib.dump(sessions_data, f, indent=2)
                        print(f"[CONFIG] #{idx}: migration complete — standby creation will be scheduled", file=sys.stderr)
                        # Use the migrated session as active
                        session_string = legacy_session_str
                    except Exception as exc:
                        print(f"[CONFIG] #{idx}: failed to write sessions.json after migration — {exc}", file=sys.stderr)
                        # session_string will remain empty, will create fresh on login
                else:
                    print(f"[CONFIG] #{idx}: legacy session file invalid, will create fresh session", file=sys.stderr)
            except Exception as exc:
                print(f"[CONFIG] #{idx}: error reading legacy session file — {exc}", file=sys.stderr)

        if sessions_file.exists():
            try:
                import json as json_lib
                sessions_data = json_lib.loads(sessions_file.read_text(encoding="utf-8"))

                active_str = sessions_data.get("active", {}).get("string", "") if sessions_data.get("active") else ""
                standby_str = sessions_data.get("standby", {}).get("string", "") if sessions_data.get("standby") else ""

                valid_active = _validate_string_session(active_str)
                valid_standby = _validate_string_session(standby_str)

                if valid_active:
                    session_string = active_str
                    # If standby is invalid, clear it to avoid issues later
                    if not valid_standby and standby_str:
                        sessions_data["standby"] = None
                        try:
                            json_lib.dump(sessions_data, folder / "sessions.json", indent=2)
                        except Exception:
                            pass
                elif valid_standby:
                    # Promote standby to active
                    session_string = standby_str
                    # Write back the promotion to sessions.json (swap roles)
                    now_iso = __import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat().replace("+00:00", "Z")
                    standby_data = sessions_data.get("standby") if isinstance(sessions_data.get("standby"), dict) else {}
                    sessions_data["active"] = {
                        "slot": standby_data.get("slot", "B"),
                        "string": standby_str,
                        "created_at": standby_data.get("created_at", now_iso),
                        "status": "healthy",
                        "last_probe_ok": now_iso,
                    }
                    sessions_data["standby"] = None
                    try:
                        with (folder / "sessions.json").open("w", encoding="utf-8") as f:
                            json_lib.dump(sessions_data, f, indent=2)
                        print(f"[CONFIG] #{idx}: active session invalid, promoted standby to active", file=sys.stderr)
                    except Exception:
                        pass
                else:
                    # Both invalid - clear sessions.json to start fresh
                    if active_str or standby_str:
                        print(f"[CONFIG] #{idx}: both active and standby sessions invalid — cleared sessions.json", file=sys.stderr)
                        try:
                            (folder / "sessions.json").unlink(missing_ok=True)
                        except Exception:
                            pass
                    # session_string remains empty - will create fresh session on login

            except Exception as exc:
                print(f"[CONFIG] #{idx}: error reading sessions.json — {exc}", file=sys.stderr)
                # Fall back to empty string - will create fresh session

        # Optional (v3.2.15+). Rotation settings — rotation is MANDATORY (always enabled) v3.2.15+.
        # The 'enabled' field was removed in v3.2.15; we ignore it for backward compatibility.
        raw_rot = raw.get("rotation")
        if isinstance(raw_rot, dict):
            rotation = RotationSettings(
                max_creations_per_24h=int(raw_rot.get("max_creations_per_24h", RotationSettings.max_creations_per_24h)),
                probe_interval_s=int(raw_rot.get("probe_interval_s", RotationSettings.probe_interval_s)),
                code_timeout_s=float(raw_rot.get("code_timeout_s", RotationSettings.code_timeout_s)),
            )
        else:
            rotation = RotationSettings()

        # Optional (v3.2.15+). 2FA configuration - stored directly in account.json as plaintext.
        # Load from account.json if present.
        two_fa = TwoFaConfig()
        raw_two_fa = raw.get("two_fa")
        if isinstance(raw_two_fa, dict):
            two_fa = TwoFaConfig(
                password=str(raw_two_fa.get("password", "")),
                user_id=int(raw_two_fa.get("user_id", 0) or 0),
            )
        elif isinstance(raw_two_fa, str):
            # Backward compatibility: if it was a string (old format)
            two_fa = TwoFaConfig(password=raw_two_fa)

        accounts.append(
            AccountConfig(
                index=idx,
                account_dir=folder,
                session_path=str(folder / "session"),
                api_id=api_id,
                api_hash=api_hash,
                phone=str(raw.get("phone", "")).strip(),
                log_file=str(paths.logs / f"account{idx}.log"),
                settings_dir=paths.settings / f"account{idx}",
                session_string=session_string,
                rotation=rotation,
                two_fa=two_fa,
            )
        )

    if not accounts:
        sys.exit(
            "\n[CONFIG] No valid accounts found.\n"
            "         Check your account.json files.\n"
        )

    return accounts


# ── Connection settings (v3.2.7) ───────────────────────────────────────────────

#: File (under paths.data) holding the single system-wide connection config.
#: Written by save_connection_settings(); read by load_connection_settings().
CONNECTION_FILE: str = "connection.json"


def load_connection_settings(paths: Paths) -> ConnectionSettings:
    """
    Load the system-wide connection settings from `data/connection.json`.

    Every failure mode — missing file, unreadable file, invalid JSON,
    missing/invalid fields — degrades to `ConnectionSettings.direct_default()`
    (the exact pre-3.2.7 behavior). A hand-mangled settings file can never
    leave the bot unable to connect; worst case it falls back to what 3.2.6
    did. Nothing here prints, raises, or exits.

    v3.2.7 file schema (all keys optional; unknown keys ignored):

        {
          "mode": "direct" | "socks5" | "cf",
          "socks5": {"host": str, "port": int, "username": str, "password": str},
          "cf":    {"worker_domain": str}
        }
    """
    file = paths.data / CONNECTION_FILE

    try:
        raw: dict = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ConnectionSettings.direct_default()

    if not isinstance(raw, dict):
        return ConnectionSettings.direct_default()

    mode = str(raw.get("mode", "direct")).strip().lower()
    if mode not in ("direct", "socks5", "cf"):
        return ConnectionSettings.direct_default()

    socks = raw.get("socks5") or {}
    if not isinstance(socks, dict):
        socks = {}

    cf = raw.get("cf") or {}
    if not isinstance(cf, dict):
        cf = {}

    try:
        socks_port = int(socks.get("port", 1080))
    except (ValueError, TypeError):
        socks_port = 1080
    if not (1 <= socks_port <= 65535):
        socks_port = 1080

    return ConnectionSettings(
        mode=mode,
        socks_host=str(socks.get("host", "")).strip(),
        socks_port=socks_port,
        socks_user=str(socks.get("username", "")).strip(),
        socks_pass=str(socks.get("password", "")),
        cf_worker_domain=str(cf.get("worker_domain", "")).strip().lower(),
    )


def save_connection_settings(paths: Paths, settings: ConnectionSettings) -> Exception | None:
    """
    Atomically write *settings* to `data/connection.json`.

    Uses the same write_json_file_atomic() pattern as every other settings
    file in this project: a crash mid-write can never corrupt the real file,
    only the sibling temp file. Returns the exception on failure (or None on
    success) — the caller decides how loudly to report it; the settings
    menu (settings.py, Phase 5) will surface it in Persian.
    """
    data = {
        "mode": settings.mode,
        "socks5": {
            "host": settings.socks_host,
            "port": settings.socks_port,
            "username": settings.socks_user,
            "password": settings.socks_pass,
        },
        "cf": {
            "worker_domain": settings.cf_worker_domain,
        },
    }

    paths.data.mkdir(parents=True, exist_ok=True)
    return write_json_file_atomic(
        paths.data / CONNECTION_FILE, data, indent=2, tmp_suffix=".json.tmp"
    )


__all__ = [
    "load_settings",
    "discover_accounts",
    "load_connection_settings",
    "save_connection_settings",
    "CONNECTION_FILE",
]
