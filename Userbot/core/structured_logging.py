"""
Userbot/core/structured_logging.py
════════════════════════════════════════════════════════════════
Structured lifecycle logging for incident diagnosis.

Standard lifecycle event schema (connect / disconnect / health / standby /
failover / new-auth / rotation / auth-key failures) with secret redaction.

Output: every event is written to the normal log sinks as ONE readable
line (``LIFECYCLE connect_success account=1 slot=active …``) AND carries
its full field set as loguru ``extra`` data. When
TELEWEAVE_LIFECYCLE_JSONL is set (see core/logging_setup.py) each event
is also appended to ``lifecycle.jsonl`` as a single JSON object.

`ConnectionState` below is THE connection-state enum of the project:
core/connection_manager.py and core/reconnector.py import it (they used
to define their own, with different value types).

Secret redaction lives in core/logging_setup.py (one central place, also
applied by a loguru patcher to every record); it is re-exported here.
Logging never raises: a failure while emitting an event is swallowed so
that diagnostics can never break the connection logic they describe.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

from Userbot.core.logging_setup import get_logger, mask_phone, redact_secrets

log = get_logger(__name__)

# Identifier of this process run (non-secret). It is regenerated on every
# start — it correlates the events of ONE run, it is not a persistent
# installation id.
_INSTALLATION_ID: str = uuid.uuid4().hex[:16]

# Current process ID
_PROCESS_ID: int = os.getpid()


class LifecycleEvent(str, Enum):
    """Standard lifecycle event names."""

    # Connection lifecycle
    CONNECT_START = "connect_start"
    CONNECT_SUCCESS = "connect_success"
    CONNECT_FAILED = "connect_failed"
    DISCONNECT_START = "disconnect_start"
    DISCONNECT_SUCCESS = "disconnect_success"
    DISCONNECT_TIMEOUT = "disconnect_timeout"
    DISCONNECT_ERROR = "disconnect_error"
    DISCONNECT_CANCELLED = "disconnect_cancelled"

    # Health checks
    HEALTH_CHECK_START = "health_check_start"
    HEALTH_CHECK_SUCCESS = "health_check_success"
    HEALTH_CHECK_FAILED = "health_check_failed"
    HEALTH_CHECK_TIMEOUT = "health_check_timeout"

    # Standby operations
    STANDBY_PROBE_START = "standby_probe_start"
    STANDBY_PROBE_SUCCESS = "standby_probe_success"
    STANDBY_PROBE_FAILED = "standby_probe_failed"
    STANDBY_PROBE_REJECTED = "standby_probe_rejected"

    # Failover
    FAILOVER_START = "failover_start"
    FAILOVER_SUCCESS = "failover_success"
    FAILOVER_FAILED = "failover_failed"

    # New authorization (login/import/re-login)
    NEW_AUTH_LEASE_CREATED = "new_auth_lease_created"
    NEW_AUTH_LEASE_BOUND = "new_auth_lease_bound"
    NEW_AUTH_LEASE_RELEASED = "new_auth_lease_released"
    NEW_AUTH_CODE_REQUESTED = "new_auth_code_requested"
    NEW_AUTH_CODE_RECEIVED = "new_auth_code_received"
    NEW_AUTH_SIGNIN_START = "new_auth_signin_start"
    NEW_AUTH_SIGNIN_SUCCESS = "new_auth_signin_success"
    NEW_AUTH_SIGNIN_FAILED = "new_auth_signin_failed"
    NEW_AUTH_2FA_REQUIRED = "new_auth_2fa_required"
    NEW_AUTH_2FA_SUCCESS = "new_auth_2fa_success"
    NEW_AUTH_2FA_FAILED = "new_auth_2fa_failed"
    NEW_AUTH_COMMIT = "new_auth_commit"
    NEW_AUTH_COMMIT_FAILED = "new_auth_commit_failed"

    # Session rotation
    ROTATION_STANDBY_CREATED = "rotation_standby_created"
    ROTATION_STANDBY_VERIFIED = "rotation_standby_verified"

    # Authorization failures
    AUTH_KEY_DUPLICATED = "auth_key_duplicated"
    AUTH_KEY_REVOKED = "auth_key_revoked"
    AUTH_KEY_QUARANTINED = "auth_key_quarantined"

    # State transitions
    STATE_TRANSITION = "state_transition"


class SessionSlot(str, Enum):
    """Session slot labels for correct log attribution (F-15)."""

    ACTIVE = "active"
    STANDBY = "standby"
    NEW_STANDBY = "new_standby"
    NEW_LOGIN = "new_login"
    IMPORTED = "imported"
    MANUAL_VERIFY = "manual_verify"


class ConnectionState(str, Enum):
    """Connection state names — the single definition used by ConnectionManager, AccountReconnector and the logs."""

    IDLE = "IDLE"
    RESERVED = "RESERVED"
    CONNECTING = "CONNECTING"
    CONNECTED = "CONNECTED"
    DEGRADED = "DEGRADED"
    DISCONNECTING = "DISCONNECTING"
    CLOSED = "CLOSED"
    CLOSE_UNKNOWN = "CLOSE_UNKNOWN"
    QUARANTINED = "QUARANTINED"


@dataclass(slots=True)
class LifecycleContext:
    """Context for a lifecycle operation."""

    account_index: int
    client_instance_id: str
    session_slot: SessionSlot
    transport_mode: str
    dc_id: int = 2
    auth_key_fingerprint: Optional[str] = None  # Full SHA-256 hex digest
    relay_connection_id: Optional[str] = None
    operation_id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])

    def with_fingerprint(self, fingerprint: str) -> "LifecycleContext":
        """Return a new context with fingerprint added."""
        return replace(self, auth_key_fingerprint=fingerprint)


# Secret redaction: see core/logging_setup.py (redact_secrets is re-exported).


def sanitize_exception_message(exc: BaseException) -> str:
    """Sanitize exception message for logging."""
    msg = f"{type(exc).__name__}: {str(exc)}"
    return redact_secrets(msg[:500])


def log_lifecycle_event(
    event: LifecycleEvent,
    context: LifecycleContext,
    state_before: Optional[ConnectionState] = None,
    state_after: Optional[ConnectionState] = None,
    duration_ms: Optional[int] = None,
    close_code: Optional[int] = None,
    exception: Optional[BaseException] = None,
    extra: Optional[dict[str, Any]] = None,
) -> None:
    """
    Emit a structured lifecycle event as JSON.

    This is the primary structured logging function for Phase 6 (F-16).
    All fields follow the standard schema.
    """
    entry = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "event": event.value,
        "account_index": context.account_index,
        "process_id": _PROCESS_ID,
        "installation_id": _INSTALLATION_ID,
        "operation_id": context.operation_id,
        "client_instance_id": context.client_instance_id,
        "session_slot": context.session_slot.value,
        "transport_mode": context.transport_mode,
        "dc_id": context.dc_id,
    }

    if context.auth_key_fingerprint:
        entry["auth_key_fingerprint"] = context.auth_key_fingerprint

    if context.relay_connection_id:
        entry["relay_connection_id"] = context.relay_connection_id

    if state_before:
        entry["state_before"] = state_before.value

    if state_after:
        entry["state_after"] = state_after.value

    if duration_ms is not None:
        entry["duration_ms"] = duration_ms

    if close_code is not None:
        entry["close_code"] = close_code

    if exception:
        entry["exception_type"] = type(exception).__name__
        entry["exception_message"] = sanitize_exception_message(exception)

    if extra:
        # Redact any secrets in extra fields
        sanitized_extra = {}
        for k, v in extra.items():
            if isinstance(v, str):
                sanitized_extra[k] = redact_secrets(v)
            else:
                sanitized_extra[k] = v
        entry.update(sanitized_extra)

    try:
        message = _format_event_message(entry)
        bound = log._logger.bind(lifecycle_json=json.dumps(entry, ensure_ascii=False, default=str), **entry)
        # depth=1: attribute the record to the caller of log_lifecycle_event.
        bound.opt(depth=1).info(message)
    except Exception:
        # Diagnostics must never break the operation being diagnosed.
        pass


_MESSAGE_KEYS = (
    "account_index", "session_slot", "transport_mode", "dc_id",
    "state_before", "state_after", "duration_ms", "close_code",
    "exception_type", "exception_message",
)


def _format_event_message(entry: dict[str, Any]) -> str:
    """One readable line for the normal sinks (full data stays in ``extra``)."""
    parts = [f"LIFECYCLE {entry.get('event', '?')}"]
    for key in _MESSAGE_KEYS:
        value = entry.get(key)
        if value is None:
            continue
        label = {"account_index": "account", "session_slot": "slot", "transport_mode": "transport"}.get(key, key)
        parts.append(f"{label}={value}")
    return redact_secrets(" ".join(parts))


def create_lifecycle_context(
    account_index: int,
    session_slot: SessionSlot,
    transport_mode: str,
    client_instance_id: Optional[str] = None,
    dc_id: int = 2,
    auth_key_fingerprint: Optional[str] = None,
    relay_connection_id: Optional[str] = None,
) -> LifecycleContext:
    """Create a lifecycle context with auto-generated IDs."""
    return LifecycleContext(
        account_index=account_index,
        client_instance_id=client_instance_id or uuid.uuid4().hex[:16],
        session_slot=session_slot,
        transport_mode=transport_mode,
        dc_id=dc_id,
        auth_key_fingerprint=auth_key_fingerprint,
        relay_connection_id=relay_connection_id,
    )


# Convenience functions for common lifecycle events

def log_connect_start(
    context: LifecycleContext,
    state_before: ConnectionState = ConnectionState.IDLE,
) -> None:
    """Log connection start."""
    log_lifecycle_event(
        LifecycleEvent.CONNECT_START,
        context,
        state_before=state_before,
        state_after=ConnectionState.CONNECTING,
    )


def log_connect_success(
    context: LifecycleContext,
    duration_ms: int,
    state_before: ConnectionState = ConnectionState.CONNECTING,
) -> None:
    """Log successful connection."""
    log_lifecycle_event(
        LifecycleEvent.CONNECT_SUCCESS,
        context,
        state_before=state_before,
        state_after=ConnectionState.CONNECTED,
        duration_ms=duration_ms,
    )


def log_connect_failed(
    context: LifecycleContext,
    exc: BaseException,
    duration_ms: int,
    state_before: ConnectionState = ConnectionState.CONNECTING,
    state_after: ConnectionState = ConnectionState.CLOSE_UNKNOWN,
) -> None:
    """Log failed connection (``state_after`` is what the cleanup actually reached)."""
    log_lifecycle_event(
        LifecycleEvent.CONNECT_FAILED,
        context,
        state_before=state_before,
        state_after=state_after,
        duration_ms=duration_ms,
        exception=exc,
    )


def log_disconnect_start(
    context: LifecycleContext,
    state_before: ConnectionState,
) -> None:
    """Log disconnect start."""
    log_lifecycle_event(
        LifecycleEvent.DISCONNECT_START,
        context,
        state_before=state_before,
        state_after=ConnectionState.DISCONNECTING,
    )


def log_disconnect_success(
    context: LifecycleContext,
    duration_ms: int,
    state_before: ConnectionState = ConnectionState.DISCONNECTING,
) -> None:
    """Log successful disconnect."""
    log_lifecycle_event(
        LifecycleEvent.DISCONNECT_SUCCESS,
        context,
        state_before=state_before,
        state_after=ConnectionState.CLOSED,
        duration_ms=duration_ms,
    )


def log_disconnect_timeout(
    context: LifecycleContext,
    duration_ms: int,
    state_before: ConnectionState = ConnectionState.DISCONNECTING,
) -> None:
    """Log disconnect timeout (CLOSE_UNKNOWN)."""
    log_lifecycle_event(
        LifecycleEvent.DISCONNECT_TIMEOUT,
        context,
        state_before=state_before,
        state_after=ConnectionState.CLOSE_UNKNOWN,
        duration_ms=duration_ms,
    )


def log_disconnect_error(
    context: LifecycleContext,
    exc: BaseException,
    duration_ms: int,
    state_before: ConnectionState = ConnectionState.DISCONNECTING,
) -> None:
    """Log disconnect error."""
    log_lifecycle_event(
        LifecycleEvent.DISCONNECT_ERROR,
        context,
        state_before=state_before,
        state_after=ConnectionState.CLOSE_UNKNOWN,
        duration_ms=duration_ms,
        exception=exc,
    )


def log_health_check_start(context: LifecycleContext) -> None:
    """Log health check start."""
    log_lifecycle_event(
        LifecycleEvent.HEALTH_CHECK_START,
        context,
    )


def log_health_check_success(context: LifecycleContext, duration_ms: int) -> None:
    """Log successful health check."""
    log_lifecycle_event(
        LifecycleEvent.HEALTH_CHECK_SUCCESS,
        context,
        duration_ms=duration_ms,
    )


def log_health_check_failed(
    context: LifecycleContext,
    exc: BaseException,
    duration_ms: int,
) -> None:
    """Log failed health check."""
    log_lifecycle_event(
        LifecycleEvent.HEALTH_CHECK_FAILED,
        context,
        duration_ms=duration_ms,
        exception=exc,
    )


def log_standby_probe_start(context: LifecycleContext) -> None:
    """Log standby probe start."""
    log_lifecycle_event(
        LifecycleEvent.STANDBY_PROBE_START,
        context,
    )


def log_standby_probe_success(
    context: LifecycleContext,
    duration_ms: int,
    user_id: Optional[int] = None,
) -> None:
    """Log successful standby probe."""
    extra = {"user_id": user_id} if user_id else None
    log_lifecycle_event(
        LifecycleEvent.STANDBY_PROBE_SUCCESS,
        context,
        duration_ms=duration_ms,
        extra=extra,
    )


def log_standby_probe_failed(
    context: LifecycleContext,
    exc: BaseException,
    duration_ms: int,
) -> None:
    """Log failed standby probe."""
    log_lifecycle_event(
        LifecycleEvent.STANDBY_PROBE_FAILED,
        context,
        duration_ms=duration_ms,
        exception=exc,
    )


def log_standby_probe_rejected(
    context: LifecycleContext,
    reason: str,
    active_fingerprint: str,
) -> None:
    """Log standby probe rejected (fingerprint match)."""
    log_lifecycle_event(
        LifecycleEvent.STANDBY_PROBE_REJECTED,
        context,
        extra={"reason": reason, "active_fingerprint": active_fingerprint},
    )


def log_state_transition(
    context: LifecycleContext,
    from_state: ConnectionState,
    to_state: ConnectionState,
    reason: Optional[str] = None,
) -> None:
    """Log a state transition."""
    extra = {"reason": reason} if reason else None
    log_lifecycle_event(
        LifecycleEvent.STATE_TRANSITION,
        context,
        state_before=from_state,
        state_after=to_state,
        extra=extra,
    )


def log_auth_key_duplicated(context: LifecycleContext) -> None:
    """Log AUTH_KEY_DUPLICATED event."""
    log_lifecycle_event(
        LifecycleEvent.AUTH_KEY_DUPLICATED,
        context,
    )


def log_auth_key_quarantined(
    context: LifecycleContext,
    reason: str,
) -> None:
    """Log authorization key quarantined."""
    log_lifecycle_event(
        LifecycleEvent.AUTH_KEY_QUARANTINED,
        context,
        extra={"reason": reason},
    )


def log_new_auth_lease_created(
    account_index: int,
    lease_id: str,
    phone: str,
    transport_mode: str,
) -> None:
    """Log new authorization provisional lease created."""
    context = LifecycleContext(
        account_index=account_index,
        client_instance_id=lease_id,
        session_slot=SessionSlot.NEW_LOGIN,
        transport_mode=transport_mode,
        operation_id=lease_id,
    )
    log_lifecycle_event(
        LifecycleEvent.NEW_AUTH_LEASE_CREATED,
        context,
        extra={"phone": mask_phone(phone)},
    )


def log_new_auth_lease_bound(
    account_index: int,
    lease_id: str,
    fingerprint: str,
    transport_mode: str,
) -> None:
    """Log new authorization lease bound to fingerprint."""
    context = LifecycleContext(
        account_index=account_index,
        client_instance_id=lease_id,
        session_slot=SessionSlot.NEW_LOGIN,
        transport_mode=transport_mode,
        auth_key_fingerprint=fingerprint,
        operation_id=lease_id,
    )
    log_lifecycle_event(
        LifecycleEvent.NEW_AUTH_LEASE_BOUND,
        context,
    )


def log_new_auth_lease_released(account_index: int, lease_id: str) -> None:
    """Log new authorization lease released."""
    context = LifecycleContext(
        account_index=account_index,
        client_instance_id=lease_id,
        session_slot=SessionSlot.NEW_LOGIN,
        transport_mode="unknown",
        operation_id=lease_id,
    )
    log_lifecycle_event(
        LifecycleEvent.NEW_AUTH_LEASE_RELEASED,
        context,
    )


__all__ = [
    "LifecycleEvent",
    "SessionSlot",
    "ConnectionState",
    "LifecycleContext",
    "redact_secrets",
    "sanitize_exception_message",
    "log_lifecycle_event",
    "create_lifecycle_context",
    "log_connect_start",
    "log_connect_success",
    "log_connect_failed",
    "log_disconnect_start",
    "log_disconnect_success",
    "log_disconnect_timeout",
    "log_disconnect_error",
    "log_health_check_start",
    "log_health_check_success",
    "log_health_check_failed",
    "log_standby_probe_start",
    "log_standby_probe_success",
    "log_standby_probe_failed",
    "log_standby_probe_rejected",
    "log_state_transition",
    "log_auth_key_duplicated",
    "log_auth_key_quarantined",
    "log_new_auth_lease_created",
    "log_new_auth_lease_bound",
    "log_new_auth_lease_released",
]