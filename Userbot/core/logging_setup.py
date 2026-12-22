"""
Userbot/core/logging_setup.py  (was core/logger.py)
════════════════════════════════════════════════════════════════
Centralized logging with loguru + standard logging bridge.

Provides:
- setup(log_level, log_file, terminal_level) — Initialize root logger
- add_account_handler(account_index, log_file, log_level) — Per-account logging
- get_logger(name) — Returns an AccountLogger that supports %-style formatting
- redact_secrets(text) / mask_phone(phone) — secret masking helpers

Key features:
- Colored console output
- InterceptHandler: redirects ALL standard logging (telethon, aiohttp) to loguru
- AccountLogger: supports both `log.info("text %s", arg)` AND `log.info("text {var}")`
- Central secret redaction (loguru patcher): every record — app logs, intercepted
  third-party logs and exception arguments — passes through redact_secrets()
- Automatic file rotation (50 MB) and retention (7 days)
- Per-account log filtering (exact account match)

Why this module is not wired through dependency injection: loguru's
`logger` is itself a process-wide singleton by the library's design (like
the stdlib `logging` module it wraps). `_configured` / `_account_handlers`
are sink bookkeeping, not application state — a deliberate exception.

Per-account filtering: a record reaches an account's file only if it has
BOTH a bound `name` (it came from `get_logger()`, i.e. this project's own
code) AND `extra["account"] == account_index` (set via
`logger.contextualize(account=...)` in composition_root.start_account()
and AccountReconnector.run()). Third-party records forwarded by
InterceptHandler have no `name`, so they are excluded from per-account
files — and the format string's `{extra[name]}` can never raise KeyError.

Sinks: file sinks use `enqueue=True` (file I/O on a background thread, so
slow Android storage can never stall the event loop) and `delay=True`
(the file is opened on first write; avoids permission errors right after
mkdir and rotation collisions with antivirus/indexers on Windows).

Structured lifecycle events (core/structured_logging.py) are written as a
readable `key=value` message into the normal sinks. When the environment
variable TELEWEAVE_LIFECYCLE_JSONL is truthy they are additionally written
as one JSON object per line to `lifecycle.jsonl` next to the main log.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import inspect
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

from loguru import logger


# ── Secret redaction ─────────────────────────────────────────────────────────
#
# Telethon's StringSession is "1" + urlsafe-base64 (alphabet A-Z a-z 0-9 - _,
# NOT + /). The pattern therefore accepts both alphabets; the previous
# "+/=" only class stopped at the first "-" or "_" and left (almost) every
# real session string unredacted. "=" is deliberately allowed right before
# the string (``session=1AbC…``) — it is only excluded from the *inside*
# lookbehind of larger alphanumeric tokens.

_SECRET_PATTERNS: list[tuple[str, str]] = [
    # API hash: exactly 32 hex chars (boundaries keep longer hex digests,
    # e.g. the 64-char SHA-256 key fingerprint, intact).
    (r"(?<![0-9a-fA-F])[0-9a-fA-F]{32}(?![0-9a-fA-F])", "[REDACTED_API_HASH]"),
    # StringSession: "1" + ≥150 chars of base64/urlsafe-base64 (real ones ≈ 350).
    (r"(?<![A-Za-z0-9_\-+/])1[A-Za-z0-9_\-+/=]{150,}", "[REDACTED_STRINGSESSION]"),
    # Phone number in E.164 format
    (r"\+[1-9][0-9]{6,14}", "[REDACTED_PHONE]"),
    # key=value / key: value / JSON "key": "value" forms
    (r"password[\"']?\s*[=:]\s*[\"']?[^\s\"',}]+", "password=[REDACTED]"),
    (r"(?<![A-Za-z0-9_])token[\"']?\s*[=:]\s*[\"']?[^\s\"',}]+", "token=[REDACTED]"),
    # Login codes are 4-8 digits; "status_code=200"/"error_code: 400" are NOT codes.
    (r"(?<![A-Za-z0-9_])code[\"']?\s*[=:]\s*[\"']?\d{4,8}", "code=[REDACTED]"),
]

_COMPILED_SECRET_PATTERNS = [(re.compile(p, re.IGNORECASE), r) for p, r in _SECRET_PATTERNS]


def redact_secrets(message: str) -> str:
    """Redact known secret patterns (API hash, session string, phone, password, token, code)."""
    if not isinstance(message, str) or not message:
        return message
    for pattern, replacement in _COMPILED_SECRET_PATTERNS:
        message = pattern.sub(replacement, message)
    return message


def mask_phone(phone: str | None) -> str:
    """Mask a phone number for logs/messages: ``+989123456789`` → ``+98*******89``."""
    if not phone:
        return ""
    p = str(phone).strip()
    if len(p) <= 6:
        return "***"
    return p[:3] + "*" * (len(p) - 5) + p[-2:]


def _redact_patcher(record: dict) -> None:
    """Loguru patcher: redact the message and the arguments of a logged exception.

    Never raises — logging must not break the code that logs.
    """
    try:
        record["message"] = redact_secrets(record["message"])
        exc = record.get("exception")
        value = getattr(exc, "value", None) if exc is not None else None
        if value is not None and getattr(value, "args", None):
            new_args = tuple(redact_secrets(a) if isinstance(a, str) else a for a in value.args)
            if new_args != value.args:
                value.args = new_args
    except Exception:
        pass


# ── Telethon Noise Filter ────────────────────────────────────────────────────

class _TelethonNoiseFilter(logging.Filter):
    """
    Suppresses recurring Telethon-internal messages that fire during every
    network disconnect but carry no actionable information.

    These describe Telethon's *internal* attempt to recover (which we've
    disabled via ``auto_reconnect=False``), not anything wrong in our code.

    Filtered substrings:
    • "Automatic reconnection failed"   — Telethon's own retry counter
    • "exception in shielded future"    — asyncio shield tear-down noise
    • "Future exception was never retrieved" — dropped asyncio.Task warning
    • "Server resent the older message" — noise during reconnect races

    Anything else passes, so genuinely new failure modes still surface.

    Python applies a *logger's* filters only to records logged directly on
    that logger — not to records from its child loggers (telethon.network.*).
    The filter is therefore attached to the InterceptHandler (see setup());
    ``name_prefix`` restricts it to Telethon's loggers there so unrelated
    messages sharing a substring are never swallowed. ``name_prefix=None``
    (the default) applies the substring test to every record.
    """

    _NOISE_SUBSTRINGS: tuple[str, ...] = (
        "Automatic reconnection failed",
        "exception in shielded future",
        "Future exception was never retrieved",
        "Server resent the older message",
    )

    def __init__(self, name: str = "", name_prefix: str | None = None) -> None:
        super().__init__(name)
        self._name_prefix = name_prefix

    def filter(self, record: logging.LogRecord) -> bool:
        if self._name_prefix and not record.name.startswith(self._name_prefix):
            return True
        msg = record.getMessage()
        return not any(noise in msg for noise in self._NOISE_SUBSTRINGS)


# ── Terminal / file noise policy ─────────────────────────────────────────────

# Suppressed from terminal output only (still written to file logs).
_TERMINAL_NOISE_PATTERNS: tuple[str, ...] = (
    "Server resent the older message",
)

# Demoted from INFO to DEBUG for intercepted logs: Telethon's internal
# WebSocket connection chatter that floods the terminal. Matching is
# case-insensitive.
_TERMINAL_DEMOTE_PATTERNS: tuple[str, ...] = (
    "connecting to wss://",
    "connection to wss://",
    " complete!",
    "disconnecting from wss://",
    "disconnected from wss://",
    "application data after close notify",
)

# Suppressed entirely from console AND file logs: extremely verbose Telethon
# protocol messages with no operational value (they cause log-rotation
# spam on Windows). Matching is case-insensitive.
_FILE_SUPPRESS_PATTERNS: tuple[str, ...] = (
    "assigned msg_id",
    "getting difference for channel",
    "got difference for channel",
    "getting difference for account",
    "got difference for account",
    "timeout waiting for updates expired",
)


def _is_terminal_noise(message: str) -> bool:
    """Check if a message should be suppressed from terminal output."""
    return any(pattern in message for pattern in _TERMINAL_NOISE_PATTERNS)


def _should_demote_to_debug(message: str) -> bool:
    """Check if a message should be demoted from INFO to DEBUG (case-insensitive)."""
    lowered = message.lower()
    return any(pattern in lowered for pattern in _TERMINAL_DEMOTE_PATTERNS)


def _should_suppress_in_file(message: str) -> bool:
    """Check if a message should be suppressed entirely (case-insensitive)."""
    lowered = message.lower()
    return any(pattern in lowered for pattern in _FILE_SUPPRESS_PATTERNS)


# ── Intercept Handler ────────────────────────────────────────────────────────

class InterceptHandler(logging.Handler):
    """
    Redirect ALL standard logging (telethon, aiohttp, urllib3, etc.) to loguru.

    This routes third-party logs through loguru's formatter so they get a
    timestamp/level and the central redaction.
    """

    def emit(self, record: logging.LogRecord) -> None:
        # Get corresponding Loguru level
        try:
            level: str | int = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno

        # Demote specific Telethon WebSocket connection logs from INFO to DEBUG.
        message = record.getMessage()
        if level == "INFO" and _should_demote_to_debug(message):
            level = "DEBUG"

        # Find the frame that actually issued the log call. Starting from
        # inspect.currentframe() (this method's own frame) and walking back
        # over the stdlib-logging frames is the loguru-documented recipe.
        # (logging.currentframe() cannot be used: on Python ≥ 3.11 it returns
        # THIS frame, so every intercepted record was attributed to this
        # module instead of the real logger name.)
        frame, depth = inspect.currentframe(), 0
        logging_file = logging.__file__
        while frame is not None and (depth == 0 or frame.f_code.co_filename == logging_file):
            frame = frame.f_back
            depth += 1

        logger.opt(depth=depth, exception=record.exc_info).log(level, message)


# ── AccountLogger: %-style compatible wrapper ────────────────────────────────

class AccountLogger:
    """
    Logger wrapper that supports %-style formatting like standard logging.

    Usage (both styles work):
        log.info("User %d logged in", user_id)      # %-style OK
        log.info("User {id} logged in", id=user_id) # {}-style OK
        log.success("Reconnected.")                  # loguru extra levels OK
        log.log("INFO", "msg %s", arg)               # generic level OK
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self._logger = logger.bind(name=name)

    @staticmethod
    def _format(msg: str, args: tuple) -> str:
        """Format message with %-style args (like standard logging)."""
        if not args:
            return msg
        try:
            return msg % args
        except (TypeError, ValueError):
            # Fallback: concatenate
            return str(msg) + " " + " ".join(str(a) for a in args)

    def debug(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self._logger.opt(depth=1).debug(self._format(msg, args), **kwargs)

    def info(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self._logger.opt(depth=1).info(self._format(msg, args), **kwargs)

    def warning(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self._logger.opt(depth=1).warning(self._format(msg, args), **kwargs)

    def warn(self, msg: str, *args: Any, **kwargs: Any) -> None:
        """stdlib-compatible alias of :meth:`warning`."""
        self._logger.opt(depth=1).warning(self._format(msg, args), **kwargs)

    def error(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self._logger.opt(depth=1).error(self._format(msg, args), **kwargs)

    def exception(self, msg: str, *args: Any, **kwargs: Any) -> None:
        # opt(depth=1) keeps the caller's frame; exception=True captures
        # sys.exc_info() automatically — same as loguru's own .exception().
        self._logger.opt(depth=1, exception=True).error(
            self._format(msg, args), **kwargs
        )

    def critical(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self._logger.opt(depth=1).critical(self._format(msg, args), **kwargs)

    def trace(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self._logger.opt(depth=1).trace(self._format(msg, args), **kwargs)

    def success(self, msg: str, *args: Any, **kwargs: Any) -> None:
        """Loguru's SUCCESS level (between INFO and WARNING)."""
        self._logger.opt(depth=1).success(self._format(msg, args), **kwargs)

    def log(self, level: str | int, msg: str, *args: Any, **kwargs: Any) -> None:
        """Generic level log, mirroring loguru's logger.log()."""
        self._logger.opt(depth=1).log(level, self._format(msg, args), **kwargs)


# ── Global state ─────────────────────────────────────────────────────────────
# See module docstring for why this stays module-level instead of DI'd.

_configured = False
_account_handlers: dict[int, int] = {}

_FILE_TIME_FMT = "{time:YYYY-MM-DD HH:mm:ss}"


def _file_format(record: dict) -> str:
    """One file sink serves both app logs (bound ``name``) and intercepted
    third-party logs (no ``name``); the format is chosen per record.

    (Two sinks on the same path would each rotate/compress the same file
    independently — a race, and on Windows a PermissionError.)
    """
    if "name" in record["extra"]:
        return _FILE_TIME_FMT + " | {level: <8} | {extra[name]} | {message}\n{exception}"
    return _FILE_TIME_FMT + " | {level: <8} | {name} | {message}\n{exception}"


def _env_truthy(key: str) -> bool:
    return os.environ.get(key, "").strip().lower() in ("1", "true", "yes", "on")


def _env_level(key: str, default: int) -> int:
    """Read a stdlib logging level name from the environment (e.g. ``DEBUG``)."""
    raw = os.environ.get(key, "").strip().upper()
    if not raw:
        return default
    level = logging.getLevelName(raw)
    return level if isinstance(level, int) else default


# ── Setup ────────────────────────────────────────────────────────────────────

def setup(
    log_level: str = "DEBUG",
    log_file: str | None = None,
    terminal_level: str = "INFO",
) -> None:
    """
    Initialize the root logger with console + optional file output.

    This function:
    1. Removes the default loguru handler
    2. Installs InterceptHandler to capture ALL standard logging
    3. Quiets noisy third-party loggers at their source
    4. Installs the central secret-redaction patcher
    5. Adds colored console output
    6. Optionally adds rotating file output

    Must be called before ``add_account_handler()`` (it resets all sinks).
    Calling it again is a no-op; a second call with different arguments
    logs a warning instead of silently ignoring them.

    Args:
        log_level: Level for the FILE sinks (main log and every per-account
            file). Defaults to "DEBUG" so full detail is always captured on
            disk regardless of what the terminal shows.
        log_file: Path to the main rotating log file, or ``None`` to
            skip file logging entirely (console only).
        terminal_level: Level for the console sinks only. Defaults to
            "INFO"; independent of ``log_level`` so raising file verbosity
            for diagnostics never floods the terminal.

    Environment:
        TELETHON_LOG_LEVEL          level of the "telethon" logger tree (default INFO)
        TELETHON_NETWORK_LOG_LEVEL  level of "telethon.network" (default: same)
        TELEWEAVE_LIFECYCLE_JSONL   write lifecycle events as JSON lines too
    """
    global _configured

    if _configured:
        logger.bind(name=__name__).debug(
            "logging_setup.setup() called again — ignored (already configured)"
        )
        return

    # Remove the default loguru handler (and any sink added earlier; the
    # account-handler bookkeeping would then point at removed ids).
    logger.remove()
    _account_handlers.clear()

    # Central redaction for every record from every source.
    logger.configure(patcher=_redact_patcher)

    # ── Intercept ALL standard logging (telethon, etc.) ──
    intercept = InterceptHandler()
    # Handler-level filter: unlike a logger-level filter it also sees the
    # records of child loggers (telethon.network.mtprotosender, …).
    intercept.addFilter(_TelethonNoiseFilter(name_prefix="telethon"))
    logging.basicConfig(handlers=[intercept], level=0, force=True)

    # Quiet third-party loggers at the SOURCE: a record dropped by its
    # logger's level is never built, formatted or pattern-matched (the old
    # root level 0 made every Telethon DEBUG record travel the whole
    # pipeline only to be thrown away).
    telethon_level = _env_level("TELETHON_LOG_LEVEL", logging.INFO)
    logging.getLogger("telethon").setLevel(telethon_level)
    logging.getLogger("telethon.network").setLevel(_env_level("TELETHON_NETWORK_LOG_LEVEL", telethon_level))
    logging.getLogger("telethon.crypto").setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.WARNING)

    # ── Console handler for our app logs (with 'name' binding) ──
    logger.add(
        sys.stderr,
        format=(
            "<green>{time:YYYY-MM-DD HH:mm:ss}</green> | "
            "<level>{level: <8}</level> | "
            "<cyan>{extra[name]}</cyan> | "
            "<level>{message}</level>"
        ),
        level=terminal_level.upper(),
        colorize=True,
        backtrace=False,
        diagnose=False,
        filter=lambda record: "name" in record["extra"] and not _should_suppress_in_file(record["message"]),
    )

    # ── Console handler for intercepted logs (telethon, etc.) ──
    # Respects terminal_level so external library connection logs only
    # appear in the terminal when DEBUG is enabled; verbose protocol spam
    # is suppressed entirely.
    logger.add(
        sys.stderr,
        format=(
            "<green>{time:YYYY-MM-DD HH:mm:ss}</green> | "
            "<level>{level: <8}</level> | "
            "<yellow>{name}</yellow> | "
            "<level>{message}</level>"
        ),
        level=terminal_level.upper(),
        colorize=True,
        backtrace=False,
        diagnose=False,
        filter=lambda record: (
            "name" not in record["extra"]
            and not _is_terminal_noise(record["message"])
            and not _should_suppress_in_file(record["message"])
        ),
    )

    # ── File handler (main log) ──
    if log_file:
        log_path = Path(log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)

        # ONE sink for app logs and intercepted third-party logs.
        logger.add(
            str(log_path),
            format=_file_format,
            level=log_level.upper(),
            rotation="50 MB",  # larger rotation = fewer rotations = less Windows lock contention
            retention="7 days",
            compression="zip",
            encoding="utf-8",
            backtrace=False,
            diagnose=False,
            filter=lambda record: not _should_suppress_in_file(record["message"]),
            enqueue=True,
            delay=True,
        )

        # Optional machine-readable lifecycle events (one JSON object per line).
        if _env_truthy("TELEWEAVE_LIFECYCLE_JSONL"):
            logger.add(
                str(log_path.with_name("lifecycle.jsonl")),
                format="{extra[lifecycle_json]}",
                level="INFO",
                rotation="20 MB",
                retention="7 days",
                compression="zip",
                encoding="utf-8",
                backtrace=False,
                diagnose=False,
                filter=lambda record: "lifecycle_json" in record["extra"],
                enqueue=True,
                delay=True,
            )

    _configured = True


# ── Per-account logging ──────────────────────────────────────────────────────

def add_account_handler(
    account_index: int,
    log_file: str,
    log_level: str = "INFO",
) -> None:
    """
    Add a per-account log file handler.

    Each account gets its own rotating log file. A handler that already
    exists for this account index is REPLACED (the previous sink is
    released first), so a changed log path or a re-added account never
    keeps writing to a stale file.

    Call after ``setup()``.
    """
    if account_index in _account_handlers:
        remove_account_handler(account_index)

    log_path = Path(log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    # Default-argument capture avoids the late-binding closure pitfall.
    def _account_filter(record: dict, _idx: int = account_index) -> bool:
        return (
            "name" in record["extra"]
            and record["extra"].get("account") == _idx
            and not _should_suppress_in_file(record["message"])
        )

    handler_id = logger.add(
        str(log_path),
        format="{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {extra[name]} | {message}",
        level=log_level.upper(),
        rotation="50 MB",
        retention="7 days",
        compression="zip",
        encoding="utf-8",
        filter=_account_filter,
        # Exception tracebacks must never print variable values: `diagnose`
        # defaults to True in loguru and would write api_hash, session
        # strings and 2FA passwords found in local variables into this file.
        backtrace=False,
        diagnose=False,
        enqueue=True,
        delay=True,
    )

    _account_handlers[account_index] = handler_id


# ── Logger factory ───────────────────────────────────────────────────────────

def get_logger(name: str) -> AccountLogger:
    """
    Return an AccountLogger bound to the given module name.

    The returned logger supports %-style formatting:
        log.info("User %d logged in", user_id)

    And also {}-style:
        log.info("User {id} logged in", id=user_id)
    """
    return AccountLogger(name)


# ── Utilities ────────────────────────────────────────────────────────────────

def remove_account_handler(account_index: int) -> None:
    """Remove the log handler for a specific account (no-op if already gone)."""
    handler_id = _account_handlers.pop(account_index, None)
    if handler_id is None:
        return
    try:
        logger.remove(handler_id)
    except ValueError:
        # Already removed (e.g. by a global logger.remove()).
        pass


# ── Public API ───────────────────────────────────────────────────────────────

__all__ = [
    "setup",
    "add_account_handler",
    "get_logger",
    "remove_account_handler",
    "redact_secrets",
    "mask_phone",
    "AccountLogger",
    "InterceptHandler",
    "_TelethonNoiseFilter",
]
