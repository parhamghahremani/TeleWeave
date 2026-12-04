"""
Userbot/config/models.py
════════════════════════════════════════════════════════════════
Configuration *models* — plain, immutable data. No file I/O, no
environment reads, no `sys.exit()`, nothing that runs at import
time. That is deliberate: models.py can be imported anywhere
(including in tests) without side effects. Everything that actually
touches disk or the environment lives in config/loader.py instead.

This mirrors the original config.py exactly in terms of *content*
(same fields, same defaults, same directory layout) — only the
loading side effects have been moved out.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

# ── Directory layout ──────────────────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class Paths:
    """
    Directory layout for the running bot, all derived from a single base
    directory (the `userbot/` package directory, same as the original
    `BASE_DIR = Path(__file__).parent`).

    Attributes:
        base:      `userbot/` — the package root.
        accounts:  `userbot/accounts/` — one numbered sub-folder per account.
        data:      `userbot/data/` — runtime data root.
        settings:  `userbot/data/settings/` — per-account module settings.
        logs:      `userbot/data/logs/` — rotating log files.
        modules:   `userbot/modules/` — hot-reloadable core plugin files
                   (always loaded, every account, no opt-out).
        modules_extra: `userbot/modules_extra/` — hot-reloadable *optional*
                   plugin files (v3.1.0). Ships with the repo and is
                   git-tracked exactly like `modules/` — unlike
                   `data/settings/`, nothing here is runtime-generated,
                   so it is intentionally not part of `ensure()` below.
                   Which files are actually active is a *per-account*
                   decision recorded in each account's own
                   `data/settings/account{N}/enabled_modules.json` (see
                   `core/loader.py`), not a property of this path itself.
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
        if extra_dirs:
            for d in extra_dirs:
                d.mkdir(parents=True, exist_ok=True)


# ── Global runtime settings ───────────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class Settings:
    """
    Global runtime settings, overridable via environment variables or a
    `.env` file. Same variables/defaults as the original config.py:

    | Variable                         | Default | Description                                     |
    |----------------------------------|---------|--------------------------------------------------|
    | HISTORY_LIMIT                    | 2000    | Max messages scanned by clearer modules          |
    | LOG_LEVEL                        | DEBUG   | Root logging level (file sinks only)             |
    | FAST_RECONNECT_ENABLED           | true    | Master switch for v3.1.1 fast reconnect          |
    | FAST_RECONNECT_HEALTHY_INTERVAL  | 30      | Healthy-connection check interval (seconds)      |
    | FAST_RECONNECT_PROBE_INTERVAL    | 3       | Backoff-probe interval during outages (seconds)  |

    Note: BACKOFF_START and BACKOFF_MAX were removed in v3.2.12 as they
    were never consumed by core/reconnector.py (its backoff formulas are
    hardcoded). The fast-reconnect settings are read directly from the
    environment by core/reconnector.py; they are listed here for
    discoverability as the single inventory of all configurable values.
    """
    history_limit: int = 2000
    # v3.1.9: this now controls FILE sink verbosity only (main.log and
    # every per-account file). The terminal's own default level is
    # independently "INFO" (see core/logging_setup.py's setup()
    # `terminal_level` parameter) — previously this single field also
    # governed the console, so the "DEBUG" default here meant every
    # DEBUG-level call in the codebase scrolled past in a live terminal
    # by default. Raising or lowering this value now only affects what's
    # captured on disk, not what's shown live.
    log_level:     str = "DEBUG"

    # v3.1.1 — documented here for discoverability; NOT wired through this
    # object at runtime (core/reconnector.py reads the corresponding
    # FAST_RECONNECT_* environment variables directly). These fields exist
    # so `Settings` remains a complete inventory of configurable values
    # even though the reconnector doesn't currently receive a `Settings`
    # instance at all (composition_root.py constructs `AccountReconnector`
    # with just `(ac, loader)`). Wiring these through end-to-end — passing
    # `Settings` into `AccountReconnector` via `config/loader.py` and
    # `app/composition_root.py` — is a natural follow-up if a single
    # source of truth for all config becomes worth the extra plumbing;
    # out of scope for this release, which only touched
    # `core/reconnector.py`, this file, `README.md`, `VERSION`, and
    # `CHANGELOG.md`.
    fast_reconnect_enabled:          bool  = True
    fast_reconnect_healthy_interval: float = 30.0
    fast_reconnect_probe_interval:   float = 3.0


# ── ConnectionSettings (v3.2.7) ────────────────────────────────────────────────

#: Valid values for ConnectionSettings.mode.
#:   "direct" — plain MTProto to Telegram IPs (the pre-3.2.7 behavior, default)
#:   "socks5" — route the MTProto stream through a SOCKS5 proxy
#:   "cf"     — Cloudflare route: MTProto-over-WebSocket through
#:              *.web.telegram.org (Telegram's own web endpoints, which sit
#:              behind Cloudflare), optionally via a personal Cloudflare
#:              Worker when even the web domains are blocked.
CONNECTION_MODES: tuple[str, ...] = ("direct", "socks5", "cf")


@dataclass(frozen=True, slots=True)
class ConnectionSettings:
    """
    Global (system-wide) connection settings — v3.2.7.

    Deliberately NOT per-account: the whole process (the running bot for
    every account AND the short-lived login/verify clients built by
    account_management/cli.py) shares one connection configuration, per
    the owner's explicit design decision.

    Loaded from `data/connection.json` by config/loader.py's
    load_connection_settings(). Missing file / missing fields / invalid
    values all degrade to the pre-3.2.7 direct-connection behavior — a
    broken or hand-mangled settings file can never make the bot unable
    to connect at all; worst case it falls back to what 3.2.6 did.

    Attributes:
        mode:        "direct" | "socks5" | "cf" (see CONNECTION_MODES).
        socks_host:  SOCKS5 proxy hostname/IP (socks5 mode only).
        socks_port:  SOCKS5 proxy port (socks5 mode only).
        socks_user:  Optional SOCKS5 username; "" = no auth.
        socks_pass:  Optional SOCKS5 password; "" = no auth.
        cf_worker_domain: Optional personal Cloudflare Worker domain
                     (cf mode only). Empty string = no worker — connect
                     directly to Telegram's own `*.web.telegram.org`
                     endpoints (zero-configuration CF route). When set,
                     the same WebSocket transport targets
                     `wss://<domain>/<dc-host>/apiws` instead, and the
                     worker relays to Telegram.
    """
    mode: str = "direct"
    socks_host: str = ""
    socks_port: int = 1080
    socks_user: str = ""
    socks_pass: str = ""
    cf_worker_domain: str = ""

    @classmethod
    def direct_default(cls) -> ConnectionSettings:
        """The exact pre-3.2.7 behavior, used whenever anything is missing."""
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
        return "Direct connection"

    def __post_init__(self) -> None:
        if self.mode not in CONNECTION_MODES:
            raise ValueError(
                f"Unknown connection mode {self.mode!r} "
                f"(expected one of {CONNECTION_MODES})"
            )


# ── AccountConfig ─────────────────────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class RotationSettings:
    """
    Session rotation configuration (v3.2.15+).

    Rotation is MANDATORY for all accounts (enabled by default, non-configurable).
    The 'enabled' field was removed in v3.2.15 — rotation is always on.
    This dataclass exists only for backward compatibility when loading old
    account.json files that may have had a rotation section.

    Attributes:
        max_creations_per_24h: Circuit breaker limit for automated standby creation (hardcoded: 2).
        probe_interval_s:     Deprecated — periodic standby probe removed (standby is COLD, probe on-demand only).
        code_timeout_s:       Timeout for automated login code extraction (seconds) (hardcoded: 90).
    """
    # enabled field REMOVED — rotation is always enabled for all accounts
    max_creations_per_24h: int   = 2
    probe_interval_s:     int   = 0  # deprecated, unused (standby is COLD)
    code_timeout_s:       float = 90.0


@dataclass(frozen=True, slots=True)
class TwoFaConfig:
    """
    2FA configuration (v3.2.15+ simplified).

    Stores the 2FA password directly in account.json for simple automated standby creation.
    No passphrase, no vault, no encryption — direct plaintext storage for simplicity.

    Attributes:
        password: The 2FA password from Telegram (if 2FA is enabled).
    """
    password: str = ""


@dataclass(frozen=True, slots=True)
class AccountConfig:
    """
    Immutable configuration snapshot for a single Telegram account.
    Built once at startup by config.loader.discover_accounts() and never
    mutated afterward — identical shape to the original config.py version.

    Attributes:
        index:        Numeric folder name (1, 2, 3, …).
        account_dir:  Absolute path to accounts/N/.
        session_path: Path to the Telethon session file *without* the
                      .session extension.
        api_id:       Telegram API application ID.
        api_hash:     Telegram API application hash.
        phone:        E.164 phone number, e.g. "+989123456789".
        log_file:     Absolute path to the per-account log file.
        settings_dir: Absolute path to the per-account settings directory.
        session_string: Optional Telethon StringSession value, loaded
                      from sessions.json's active session (v3.2.15+).
                      sessions.json is now the single source of truth for
                      sessions. account.json no longer stores session_string.
                      When set (non-empty), core/telegram_client.py
                      connects via StringSession instead of the file-based
                      session at session_path — session_path is still
                      always populated for backward compatibility (e.g.
                      account_management/cli.py's file-session tooling)
                      but is simply not used to build the client in that
                      case.
        rotation:     Optional session rotation settings (v3.2.15+).
                      Defaults to RotationSettings() which is disabled.
        two_fa:       Optional 2FA configuration (v3.2.15+ simplified).
                      Stores the 2FA password directly for automated standby creation.
    """
    index:          int
    account_dir:    Path
    session_path:   str
    api_id:         int
    api_hash:       str
    phone:          str
    log_file:       str
    settings_dir:   Path
    session_string: str = ""
    rotation:       RotationSettings = field(default_factory=RotationSettings)
    two_fa:         TwoFaConfig = field(default_factory=TwoFaConfig)


__all__ = ["Paths", "Settings", "AccountConfig", "ConnectionSettings", "CONNECTION_MODES"]
