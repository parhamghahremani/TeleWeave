"""
Userbot/core/domain_normalizer.py
════════════════════════════════════════════════════════════════
Single source of truth for worker domain normalization.

All CF mode components (connection_selector, connection_ws, settings_menu,
config loader) should import from here to ensure consistent domain handling.

Accepted input (case-insensitive, surrounding whitespace ignored):
    example.com
    sub.example.com
    example-domain.workers.dev
    https://example.com        (scheme http/https/ws/wss is stripped)
    https://example.com/       (trailing slash(es) are stripped)

Rejected (clean_worker_domain → None, normalize_worker_domain → ""):
    example.com/path           (a path is not a hostname)
    example.com:8787           (the relay always dials port 443)
    user@example.com, ?query, #fragment, spaces inside the value
    localhost, IP addresses    (a Worker is always a public DNS name)
    labels longer than 63 characters, empty labels (``a..b.com``),
    labels starting/ending with ``-``

v3.2.15+: consolidated from three duplicate implementations.
═════════════════════════════════════════════════════════════════
"""
import re

# One DNS label: 1-63 chars, alphanumeric at both ends, hyphens inside.
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
# The TLD starts with a letter (this also admits punycode ``xn--…``).
_TLD = r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])"

# Validate and extract a bare hostname from user input.
_DOMAIN_CLEAN_RE = re.compile(
    r"^\s*(?:(?:https?|wss?)://)?"
    r"((?:" + _LABEL + r"\.)+" + _TLD + r")"
    r"\.?(?:/+)?\s*$",
    re.IGNORECASE,
)

#: RFC 1035: a full hostname is at most 253 characters.
_MAX_HOSTNAME_LEN = 253


def clean_worker_domain(raw: str) -> str | None:
    """
    Validate and normalize a pasted worker URL to a bare lowercase hostname,
    or ``None`` if the input is not a valid public hostname.

    Used by the settings menu and the config loader for input validation.
    """
    if not isinstance(raw, str):
        return None
    m = _DOMAIN_CLEAN_RE.match(raw)
    if not m:
        return None
    host = m.group(1).lower()
    return host if len(host) <= _MAX_HOSTNAME_LEN else None


def normalize_worker_domain(domain: str) -> str:
    """
    Normalize a worker domain to a bare lowercase hostname.

    - Strips an http(s)/ws(s) scheme and trailing slashes.
    - Returns ``""`` (meaning "no usable Worker domain") for invalid input
      instead of passing the raw text through. Callers treat ``""`` as
      "not configured", so a mangled value can never be dialed as if it
      were a hostname (the old behaviour produced confusing DNS errors).
    """
    return clean_worker_domain(domain) or ""


__all__ = [
    "normalize_worker_domain",
    "clean_worker_domain",
]
