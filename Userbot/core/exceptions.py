"""
Userbot/core/exceptions.py
==================
Structured exception hierarchy for the entire userbot project.

All application-level exceptions inherit from ``UserbotError`` so callers
can catch the entire tree with a single ``except UserbotError`` clause while
still being able to target specific sub-types when needed.

Hierarchy
---------
UserbotError
├── LoaderError
│   └── ModuleImportError
├── RegistryError
│   └── LoaderNotFoundError
└── ConnectionLifecycleError            (also a RuntimeError — see below)
    ├── AuthorizationLostError
    ├── CloseUnknownError
    ├── KeyQuarantinedError
    ├── DuplicateKeyError
    └── CreationBlockedError

The connection-lifecycle family also derives from ``RuntimeError`` on
purpose: the connection manager used to raise bare ``RuntimeError`` for
these conditions (callers distinguished them by searching the message
text). The typed classes keep the *same message text* and the same base
class, so existing ``except RuntimeError`` handlers and message matches
keep working, while new code can use ``isinstance`` instead of string
matching.

The history of removed/dead exception classes is kept in CHANGELOG.md.
"""


class UserbotError(Exception):
    """Base class for all userbot application exceptions."""


# ── Loader / Plugin ───────────────────────────────────────────────────────────

class LoaderError(UserbotError):
    """Raised by AccountLoader when a module cannot be loaded."""


class ModuleImportError(LoaderError):
    """Raised when a module file cannot be imported."""

    def __init__(self, stem: str, cause: BaseException) -> None:
        self.stem  = stem
        self.cause = cause
        super().__init__(f"Cannot import module '{stem}': {cause}")


# ── Module registry ───────────────────────────────────────────────────────────

class RegistryError(UserbotError):
    """Raised by the module or account registry."""


class LoaderNotFoundError(RegistryError):
    """Raised when an AccountLoader is requested for an unknown account index."""

    def __init__(self, account_index: int) -> None:
        super().__init__(f"No loader registered for account #{account_index}.")


# ── Connection lifecycle (typed replacements for message-matched RuntimeErrors) ─

class ConnectionLifecycleError(UserbotError, RuntimeError):
    """Base for connection-lifecycle refusals raised by SessionConnectionManager."""


class AuthorizationLostError(ConnectionLifecycleError):
    """Transport connected, but the session is no longer authorized (revoked/unregistered).

    Typed so callers (AccountReconnector) can route it to the recovery hook
    instead of string-matching RuntimeError messages.
    """


class CloseUnknownError(ConnectionLifecycleError):
    """The previous client's closure could not be confirmed (state CLOSE_UNKNOWN).

    Connecting again with the same authorization key is blocked until the
    old client is confirmed closed.
    """


class KeyQuarantinedError(ConnectionLifecycleError):
    """The authorization key is quarantined (AUTH_KEY_DUPLICATED / confirmed dead).

    Never retried automatically; a new login (or ``clear_quarantine``) is required.
    """


class DuplicateKeyError(ConnectionLifecycleError):
    """Another live client already owns this authorization key."""


class CreationBlockedError(ConnectionLifecycleError):
    """Automated session creation is currently blocked by the CreationBreaker.

    Attributes:
        wait_seconds: Seconds until creation may be attempted again
            (0 when unknown). Callers must NOT proceed with the creation.
    """

    def __init__(self, message: str = "Session creation blocked by breaker",
                 wait_seconds: float = 0.0) -> None:
        self.wait_seconds = max(0.0, float(wait_seconds))
        super().__init__(message)


__all__ = [
    "UserbotError",
    "LoaderError",
    "ModuleImportError",
    "RegistryError",
    "LoaderNotFoundError",
    "ConnectionLifecycleError",
    "AuthorizationLostError",
    "CloseUnknownError",
    "KeyQuarantinedError",
    "DuplicateKeyError",
    "CreationBlockedError",
]
