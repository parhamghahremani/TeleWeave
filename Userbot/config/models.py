"""
Userbot/config/models.py
════════════════════════════════════════════════════════════════
Configuration *models* — plain, immutable data. No file I/O, no
environment reads, no `sys.exit()`, nothing that runs at import time.
Everything that touches disk or the environment lives in
config/loader.py.

Notes on this revision:
- Secrets (api_hash, session strings, 2FA password, proxy password) are
  excluded from `repr()` so an accidental `log.debug(account)` or a
  traceback can never leak them.
- Requires Python 3.10+ (`slots=True`).
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

# ── Directory layout ──────────────────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class Paths:
    """
    Directory layout for the running bot, derived from one base directory
    (the `userbot/` package directory).

    Attributes:
        base:          package root.
        accounts:      `accounts/` — one numbered sub-folder per account.
        data:          `data/` — runtime data root.
        settings:      `data/settings/` — per-account module settings.
        logs:          `data/logs/` — rotating log files.
        modules:       `modules/` — core plugins (always loaded).
        modules_extra: `modules_extra/` — optional plugins (git-tracked, not
                       runtime-generated, hence not part of `ensure()`;
                       which ones are active is a per-account decision).
    """
    base:          Path
    accounts:      Path
    data:          Path
    settings:      Path
    logs:          Path
    modules:       Path
    modules_extra: Path

    @classmethod
    def from_base(cls, base_dir: Path) -> Paths:
        """Build the standard directory layout from a base directory."""
        data_dir = base_dir / "data"
        return cls(
            base=base_dir,
            accounts=base_dir / "accounts",
            data=data_dir,
            settings=data_dir / "settings",
            logs=data_dir / "logs",
            modules=base_dir / "modules",
            modules_extra=base_dir / "modules_extra",
        )

    def ensure(self, extra_dirs: list[Path] | None = None) -> None:
        """Create all required runtime directories, including any extra_dirs."""
        for d in (self.data, self.settings, self.logs, self.accounts):
            d.mkdir(parents=True, exist_ok=True)
        for d in extra_dirs or ():
            d.mkdir(parents=True, exist_ok=True)


# ── Global runtime settings ───────────────────────────────────────────────────

#: Accepted values for `Settings.terminal_log_level` (loguru + stdlib names).
VALID_LOG_LEVELS: frozenset[str] = frozenset(
    {"TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"}
)


@dataclass(frozen=True, slots=True)
class Settings:
    """
    Global runtime settings. Every field except `log_level` is overridable
    through an environment variable of the SAME NAME IN UPPER CASE
    (e.g. `ws_keepalive_interval` ← `WS_KEEPALIVE_INTERVAL`); the loader
    derives the variable list from the fields, so this class is the single
    inventory and a new field needs no loader change.

    Defaults (seconds unless noted):

    | Field                                    | Default | Notes                                     |
    |------------------------------------------|---------|-------------------------------------------|
    | history_limit                            | 2000    | max messages scanned by clearer modules   |
    | log_level                                | DEBUG   | file sinks only — HARDCODED, not env      |
    | terminal_log_level                       | INFO    | console verbosity, independent of file    |
    | fast_reconnect_enabled                   | True    | master switch for fast reconnect          |
    | fast_reconnect_healthy_interval          | 30      | healthy-connection check interval         |
    | fast_reconnect_probe_interval            | 3       | probe interval during outages             |
    | fast_reconnect_min_degraded_interval     | 5       | min degraded interval (direct/socks5)     |
    | fast_reconnect_cf_healthy_interval       | 10      | CF mode healthy interval                  |
    | fast_reconnect_cf_min_degraded_interval  | 3       | CF mode min degraded interval             |
    | auth_failure_backoff_start               | 600     |                                           |
    | auth_failure_backoff_max                 | 1800    |                                           |
    | ws_keepalive_interval                    | 15      | direct/socks5                             |
    | ws_keepalive_interval_cf                 | 10      | CF mode                                   |
    | session_max_creations_24h                | 2       | circuit breaker (default for accounts)    |
    | session_code_timeout                     | 90      | login-code retrieval (default for accounts)|
    | login_connect_timeout                    | 30      | CLI                                       |
    | login_code_timeout                       | 30      | CLI                                       |
    | login_signin_timeout                     | 30      | CLI                                       |
    | login_get_me_timeout                     | 10      | CLI                                       |
    | login_max_retries                        | 5       | CLI input retries                         |
    | telegram_flood_sleep_threshold           | 0.5     |                                           |
    | telegram_request_retries                 | 3       |                                           |
    | telegram_retry_delay                     | 1.0     |                                           |
    | telegram_request_timeout                 | 15      |                                           |
    | telegram_device_model                    | Userbot | device model reported to Telegram         |

    NOTE: core/reconnector.py still reads the FAST_RECONNECT_* variables
    straight from the environment, so these fields are currently an
    inventory only. Passing this object to the reconnector (instead of
    re-reading os.environ there) would give one source of truth.
    """
    history_limit: int = 2000
    log_level: str = "DEBUG"  # file sinks only; terminal has its own level below

    fast_reconnect_enabled:                  bool  = True
    fast_reconnect_healthy_interval:         float = 30.0
    fast_reconnect_probe_interval:           float = 3.0
    fast_reconnect_min_degraded_interval:    float = 5.0
    fast_reconnect_cf_healthy_interval:      float = 10.0
    fast_reconnect_cf_min_degraded_interval: float = 3.0

    auth_failure_backoff_start: float = 600.0
    auth_failure_backoff_max:   float = 1800.0

    ws_keepalive_interval:    float = 15.0
    ws_keepalive_interval_cf: float = 10.0

    session_max_creations_24h: int   = 2
    session_code_timeout:      float = 90.0

    login_connect_timeout: float = 30.0
    login_code_timeout:    float = 30.0
    login_signin_timeout:  float = 30.0
    login_get_me_timeout:  float = 10.0
    login_max_retries:     int   = 5

    telegram_flood_sleep_threshold: float = 0.5
    telegram_request_retries:       int   = 3
    telegram_retry_delay:           float = 1.0
    telegram_request_timeout:       float = 15.0
    telegram_device_model:          str   = "Userbot"

    terminal_log_level: str = "INFO"


# ── ConnectionSettings ────────────────────────────────────────────────────────

#: Valid values for ConnectionSettings.mode.
#:   "direct" — plain MTProto to Telegram IPs (default)
#:   "socks5" — MTProto through a SOCKS5 proxy
#:   "cf"     — MTProto-over-WebSocket via *.web.telegram.org, optionally
#:              through a personal Cloudflare Worker.
CONNECTION_MODES: tuple[str, ...] = ("direct", "socks5", "cf")


@dataclass(frozen=True, slots=True)
class ConnectionSettings:
    """
    System-wide (not per-account) connection settings, loaded from
    `data/connection.json`. Anything missing/invalid degrades to direct.

    Attributes:
        mode:             "direct" | "socks5" | "cf".
        socks_host/port:  SOCKS5 endpoint (socks5 mode).
        socks_user/pass:  optional SOCKS5 credentials ("" = no auth).
        cf_worker_domain: optional Cloudflare Worker domain (cf mode);
                          "" = use Telegram's own web endpoints.
    """
    mode: str = "direct"
    socks_host: str = ""
    socks_port: int = 1080
    socks_user: str = ""
    socks_pass: str = field(default="", repr=False)
    cf_worker_domain: str = ""

    def __post_init__(self) -> None:
        if self.mode not in CONNECTION_MODES:
            raise ValueError(
                f"Unknown connection mode {self.mode!r} "
                f"(expected one of {CONNECTION_MODES})"
            )
        if not (1 <= self.socks_port <= 65535):
            raise ValueError(f"socks_port out of range: {self.socks_port!r}")

    @classmethod
    def direct_default(cls) -> ConnectionSettings:
        """Direct connection — used whenever anything is missing."""
        return cls(mode="direct")

    def is_socks5(self) -> bool:
        """True when the mode selects SOCKS5 with a usable host."""
        return self.mode == "socks5" and bool(self.socks_host)

    def is_cf(self) -> bool:
        """True when the mode selects the Cloudflare route."""
        return self.mode == "cf"

    def describe(self) -> str:
        """One-line human summary for logs and the settings menu."""
        if self.is_cf():
            target = self.cf_worker_domain or "web.telegram.org (built-in)"
            return f"Cloudflare route via {target}"
        if self.is_socks5():
            return f"SOCKS5 proxy {self.socks_host}:{self.socks_port}"
        if self.mode == "socks5":
            return "Direct connection (SOCKS5 selected but no host configured)"
        return "Direct connection"


# ── Per-account configuration ─────────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class RotationSettings:
    """
    Session-rotation limits (rotation itself is always on).

    Per-account overrides of the global `Settings.session_*` values: the
    loader seeds the defaults from `Settings`, then applies anything found
    in account.json's optional "rotation" section.

    Attributes:
        max_creations_per_24h: circuit-breaker limit for standby creation.
        probe_interval_s:      DEPRECATED, unused (standby is cold).
        code_timeout_s:        login-code retrieval timeout (seconds).
    """
    max_creations_per_24h: int   = 2
    probe_interval_s:      int   = 0
    code_timeout_s:        float = 90.0


@dataclass(frozen=True, slots=True)
class TwoFaConfig:
    """
    2FA configuration, stored in plaintext in account.json (by design, for
    automated standby creation — protect the file's permissions).

    Attributes:
        password: the Telegram 2FA password ("" if none). Hidden from repr.
        user_id:  the account's Telegram user id (for notifier alerts).
    """
    password: str = field(default="", repr=False)
    user_id: int = 0


@dataclass(frozen=True, slots=True)
class AccountConfig:
    """
    Immutable snapshot of one Telegram account, built once at startup by
    config.loader.discover_accounts().

    Attributes:
        index:          numeric folder name (1, 2, 3, …).
        account_dir:    path to accounts/N/.
        session_path:   Telethon file-session path (no `.session` suffix);
                        kept for the CLI's file-session tooling.
        api_id/api_hash: Telegram API credentials (api_hash hidden from repr).
        phone:          E.164 number, e.g. "+989123456789".
        log_file:       per-account log file path.
        settings_dir:   per-account settings directory.
        session_string: active StringSession from sessions.json ("" = none →
                        a fresh login is needed). Hidden from repr.
        rotation:       session-rotation limits.
        two_fa:         2FA configuration.
    """
    index:          int
    account_dir:    Path
    session_path:   str
    api_id:         int
    api_hash:       str = field(repr=False)
    phone:          str
    log_file:       str
    settings_dir:   Path
    session_string: str = field(default="", repr=False)
    rotation:       RotationSettings = field(default_factory=RotationSettings)
    two_fa:         TwoFaConfig = field(default_factory=TwoFaConfig)


__all__ = [
    "Paths",
    "Settings",
    "AccountConfig",
    "ConnectionSettings",
    "RotationSettings",
    "TwoFaConfig",
    "CONNECTION_MODES",
    "VALID_LOG_LEVELS",
]
