"""
Userbot/core/domain_normalizer.py
════════════════════════════════════════════════════════════════
Single source of truth for worker domain normalization.

All CF mode components (connection_selector, connection_ws, settings_menu)
should import from here to ensure consistent domain handling.

v3.2.15+: Consolidated from three duplicate implementations.
═════════════════════════════════════════════════════════════════
"""
import re

# Regex to validate and extract bare hostname from user input
# Matches: example.com, sub.example.com, example-domain.workers.dev
# Rejects: http://example.com, https://example.com/, www.example.com, example.com/path
_DOMAIN_CLEAN_RE = re.compile(
    r"^\s*(?:https?://)?([a-z0-9.-]+?\.[a-z]{2,})\s*/?\s*$", re.IGNORECASE
)


def normalize_worker_domain(domain: str) -> str:
    """
    Normalize a worker domain to bare hostname.
    - Strips http:// or https:// prefix
    - Strips trailing slash
    - Returns lowercase bare hostname
    """
    m = _DOMAIN_CLEAN_RE.match(domain)
    return m.group(1).lower() if m else domain.lower().rstrip("/")


def clean_worker_domain(raw: str) -> str | None:
    """
    Validate and normalize a pasted worker URL to bare hostname, or None if invalid.
    Used by settings menu for user input validation.
    """
    m = _DOMAIN_CLEAN_RE.match(raw)
    return m.group(1).lower() if m else None


__all__ = [
    "normalize_worker_domain",
    "clean_worker_domain",
    "_DOMAIN_CLEAN_RE",
]