"""
Userbot/core/health_monitor.py
════════════════════════════════════════════════════════════════
HealthMonitor — Per-account health.json for observability.

Writes a machine-readable health snapshot that external tools (Prometheus,
Grafana, custom dashboards, runbook scripts) can poll.

Location: accounts/N/health.json (next to sessions.json)
Updated: on every probe, rotation, breaker change, and startup.

Schema v1:
{
  "schema": 1,
  "account_index": 1,
  "timestamp": "2026-12-02T14:30:00Z",
  "active": {"status": "healthy", "last_probe_ok": "2026-12-02T14:25:00Z", "slot": "A"},
  "standby": {"status": "healthy", "last_probe_ok": "2026-12-02T14:20:00Z", "slot": "B"},
  "rotation_count": 5,
  "last_rotation": "2026-11-28T10:15:00Z",
  "breaker": {"state": "closed", "open_until": null, "failures": 0, "creations_24h": 1},
  "consecutive_failures": 0,
  "reconnector_running": true
}
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from Userbot.core.logging_setup import get_logger
from Userbot.core.session_store import BreakerState, SessionSlot, SessionsDoc, SessionStore

log = get_logger(__name__)

# Forward reference for type hints
if False:
    from Userbot.core.creation_breaker import CreationBreaker

HEALTH_FILENAME = "health.json"
SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class ActiveHealth:
    status: str  # "healthy" | "failed" | "unprobed" | "disconnected"
    last_probe_ok: Optional[str] = None
    slot: Optional[str] = None


@dataclass(frozen=True, slots=True)
class StandbyHealth:
    status: str  # "healthy" | "failed" | "unprobed" | "missing"
    last_probe_ok: Optional[str] = None
    slot: Optional[str] = None


@dataclass(frozen=True, slots=True)
class BreakerHealth:
    state: str = "closed"  # "closed" | "open" | "half_open"
    open_until: Optional[str] = None
    failures: int = 0
    creations_24h: int = 0


@dataclass(frozen=True, slots=True)
class HealthDoc:
    """Full health.json document."""
    schema: int = SCHEMA_VERSION
    account_index: int = 0
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
    active: Optional[ActiveHealth] = None
    standby: Optional[StandbyHealth] = None
    rotation_count: int = 0
    last_rotation: Optional[str] = None
    breaker: BreakerHealth = field(default_factory=BreakerHealth)
    consecutive_failures: int = 0
    reconnector_running: bool = False


class HealthMonitor:
    """
    Per-account health.json writer.

    Reads from SessionStore and Reconnector state, writes atomic health.json.
    Intended to be called periodically (e.g., every probe_interval_s) and
    on significant events (rotation, breaker change, startup/shutdown).
    """

    def __init__(
        self,
        account_dir: Path,
        account_index: int,
        session_store: SessionStore,
        breaker: "CreationBreaker | None" = None,
    ) -> None:
        self._path = account_dir / HEALTH_FILENAME
        self._index = account_index
        self._store = session_store
        self._breaker = breaker
        self._lock = asyncio.Lock()
        self._reconnector_failures = 0
        self._reconnector_running = False

    async def set_reconnector_state(self, consecutive_failures: int, running: bool) -> None:
        """Update reconnector state (called from AccountReconnector) and persist."""
        self._reconnector_failures = consecutive_failures
        self._reconnector_running = running
        # Write to disk immediately so health.json reflects current state
        await self.update()

    async def update(self) -> None:
        """Write current health snapshot to health.json."""
        async with self._lock:
            doc = await self._store.load()
            now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

            # Build active health
            active_health = None
            if doc and doc.active:
                active_health = ActiveHealth(
                    status=doc.active.status,
                    last_probe_ok=doc.active.last_probe_ok,
                    slot=doc.active.slot,
                )

            # Build standby health
            standby_health = None
            if doc and doc.standby:
                standby_health = StandbyHealth(
                    status=doc.standby.status,
                    last_probe_ok=doc.standby.last_probe_ok,
                    slot=doc.standby.slot,
                )
            elif doc:
                standby_health = StandbyHealth(status="missing")

            # Build breaker health - use breaker instance if available (has auto-transitioned state)
            breaker_health = BreakerHealth()
            if self._breaker is not None:
                state = self._breaker.get_state()
                breaker_health = BreakerHealth(
                    state=state.state,
                    open_until=state.open_until,
                    failures=state.failures,
                    creations_24h=len(state.creations_24h),
                )
            elif doc and doc.breaker:
                breaker_health = BreakerHealth(
                    state=doc.breaker.state,
                    open_until=doc.breaker.open_until,
                    failures=doc.breaker.failures,
                    creations_24h=len(doc.breaker.creations_24h),
                )

            rotation_count = doc.rotation_count if doc else 0
            last_rotation = doc.last_rotation if doc else None

            health_doc = HealthDoc(
                schema=SCHEMA_VERSION,
                account_index=self._index,
                timestamp=now_iso,
                active=active_health,
                standby=standby_health,
                rotation_count=rotation_count,
                last_rotation=last_rotation,
                breaker=breaker_health,
                consecutive_failures=self._reconnector_failures,
                reconnector_running=self._reconnector_running,
            )

            await self._atomic_write(health_doc)

    async def _atomic_write(self, health_doc: HealthDoc) -> None:
        """Crash-consistent atomic write (same pattern as SessionStore)."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_suffix(".json.tmp")

        # Serialize to dict
        data = {
            "schema": health_doc.schema,
            "account_index": health_doc.account_index,
            "timestamp": health_doc.timestamp,
            "rotation_count": health_doc.rotation_count,
            "last_rotation": health_doc.last_rotation,
            "consecutive_failures": health_doc.consecutive_failures,
            "reconnector_running": health_doc.reconnector_running,
        }

        if health_doc.active:
            data["active"] = {
                "status": health_doc.active.status,
                "last_probe_ok": health_doc.active.last_probe_ok,
                "slot": health_doc.active.slot,
            }
        if health_doc.standby:
            data["standby"] = {
                "status": health_doc.standby.status,
                "last_probe_ok": health_doc.standby.last_probe_ok,
                "slot": health_doc.standby.slot,
            }

        data["breaker"] = {
            "state": health_doc.breaker.state,
            "open_until": health_doc.breaker.open_until,
            "failures": health_doc.breaker.failures,
            "creations_24h": health_doc.breaker.creations_24h,
        }

        json_bytes = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        try:
            with open(tmp_path, "wb") as f:
                f.write(json_bytes)
                f.flush()
                os.fsync(f.fileno())
        except OSError as exc:
            log.error("Failed to write temp health file: %s", exc)
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        try:
            os.replace(tmp_path, self._path)
        except OSError as exc:
            log.error("Failed to replace health file: %s", exc)
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        # fsync directory (POSIX)
        if hasattr(os, "sync"):
            try:
                dir_fd = os.open(self._path.parent, os.O_RDONLY)
                os.fsync(dir_fd)
                os.close(dir_fd)
            except OSError:
                pass

        # chmod 0600
        try:
            self._path.chmod(0o600)
        except OSError:
            pass

    async def read(self) -> Optional[HealthDoc]:
        """Read current health.json (for external tools)."""
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

        # Parse back to HealthDoc
        active = None
        if raw.get("active"):
            a = raw["active"]
            active = ActiveHealth(
                status=a["status"],
                last_probe_ok=a.get("last_probe_ok"),
                slot=a.get("slot"),
            )

        standby = None
        if raw.get("standby"):
            s = raw["standby"]
            standby = StandbyHealth(
                status=s["status"],
                last_probe_ok=s.get("last_probe_ok"),
                slot=s.get("slot"),
            )

        breaker = BreakerHealth()
        if raw.get("breaker"):
            b = raw["breaker"]
            breaker = BreakerHealth(
                state=b.get("state", "closed"),
                open_until=b.get("open_until"),
                failures=b.get("failures", 0),
                creations_24h=b.get("creations_24h", 0),
            )

        return HealthDoc(
            schema=raw.get("schema", SCHEMA_VERSION),
            account_index=raw.get("account_index", self._index),
            timestamp=raw.get("timestamp", ""),
            active=active,
            standby=standby,
            rotation_count=raw.get("rotation_count", 0),
            last_rotation=raw.get("last_rotation"),
            breaker=breaker,
            consecutive_failures=raw.get("consecutive_failures", 0),
            reconnector_running=raw.get("reconnector_running", False),
        )


__all__ = [
    "HealthMonitor",
    "HealthDoc",
    "ActiveHealth",
    "StandbyHealth",
    "BreakerHealth",
    "HEALTH_FILENAME",
    "SCHEMA_VERSION",
]