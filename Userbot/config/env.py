"""
Userbot/config/env.py
════════════════════════════════════════════════════════════════
Typed environment-variable helpers.

"How we read the environment" is kept separate from "what the values
mean" (config/models.py) and "how the final objects are assembled"
(config/loader.py).

Rules shared by every helper here:
- A variable that is unset OR blank (whitespace only) counts as unset.
- A value that cannot be parsed, or is outside the optional
  [min_value, max_value] range, falls back to *default* — a typo in
  `.env` never crashes startup and never produces a surprising value.
- Existing environment variables are never overridden by `.env`.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import math
import os
from pathlib import Path

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


# ── .env loading ──────────────────────────────────────────────────────────────

def _parse_value(value: str) -> str:
    """
    Parse the right-hand side of a KEY=VALUE line.

    - "quoted" / 'quoted' values keep everything inside the quotes
      (including '#'); anything after the closing quote is ignored.
    - Unquoted values lose a trailing ` # comment`.
    """
    value = value.strip()
    if value[:1] in ("'", '"'):
        quote = value[0]
        end = value.find(quote, 1)
        return value[1:end] if end != -1 else value[1:]
    cut = value.find(" #")
    if cut != -1:
        value = value[:cut]
    return value.strip()


def load_env_file(env_path: Path) -> None:
    """Minimal `.env` parser used when `python-dotenv` is not installed."""
    try:
        text = env_path.read_text(encoding="utf-8-sig")  # tolerate a BOM
    except (OSError, UnicodeDecodeError):
        return

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, val = line.partition("=")
        key = key.strip()
        if sep and key and key not in os.environ:
            os.environ[key] = _parse_value(val)


def load_dotenv(env_path: Path) -> None:
    """
    Load *env_path* into the process environment.

    Prefers `python-dotenv`; falls back to `load_env_file()` when the
    package isn't installed (common on a fresh Termux install).
    Existing environment variables are never overridden.
    """
    try:
        from dotenv import load_dotenv as _dotenv_load  # type: ignore[import-untyped]
    except ImportError:
        load_env_file(env_path)
    else:
        _dotenv_load(env_path, override=False)


# ── Typed readers ─────────────────────────────────────────────────────────────

def _raw(key: str) -> str | None:
    """Stripped value of *key*, or None when unset/blank."""
    value = os.environ.get(key)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _in_range(value: float, min_value: float | None, max_value: float | None) -> bool:
    if min_value is not None and value < min_value:
        return False
    if max_value is not None and value > max_value:
        return False
    return True


def env_str(key: str, default: str) -> str:
    """Read *key* as a stripped string, or *default* when unset/blank."""
    raw = _raw(key)
    return default if raw is None else raw


def env_int(
    key: str,
    default: int,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    """Read *key* as an int, or *default* on missing/invalid/out-of-range."""
    raw = _raw(key)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if _in_range(value, min_value, max_value) else default


def env_float(
    key: str,
    default: float,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    """
    Read *key* as a float, or *default* on missing/invalid/out-of-range.
    "nan" and "inf" are rejected (float() would otherwise accept them and
    silently break every timeout/interval that uses the value).
    """
    raw = _raw(key)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value):
        return default
    return value if _in_range(value, min_value, max_value) else default


def env_bool(key: str, default: bool) -> bool:
    """
    Read *key* as a bool.

    Recognised: 1/true/yes/on and 0/false/no/off (case-insensitive).
    Unset or unrecognised → *default*. (The old version returned False for
    any unrecognised text, so a typo like `FAST_RECONNECT_ENABLED=ture`
    silently disabled a feature whose default is True.)
    """
    raw = _raw(key)
    if raw is None:
        return default
    raw = raw.lower()
    if raw in _TRUE_VALUES:
        return True
    if raw in _FALSE_VALUES:
        return False
    return default


# Backward-compatible alias: the old private name was imported by loader.py.
_env_bool = env_bool


__all__ = [
    "load_dotenv",
    "load_env_file",
    "env_str",
    "env_int",
    "env_float",
    "env_bool",
    "_env_bool",
]
