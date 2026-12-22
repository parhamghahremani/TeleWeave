"""
Userbot/core/health_monitor.py
════════════════════════════════════════════════════════════════
HealthMonitor — Per-account health.json for observability.

Writes a machine-readable health snapshot that external tools (Prometheus,
Grafana, custom dashboards, runbook scripts) can poll.

Location: accounts/N/health.json (next to sessions.json)
Updated: on every probe, rotation, breaker change, and startup — but only
when the snapshot actually CHANGED (plus a heartbeat so the timestamp proves
the process is alive). Unchanged snapshots are not rewritten: the old
"write + fsync on every call" pattern wore out phone flash for nothing.

Observability must never break control flow: update() never raises (a full
disk or a locked file on Windows is logged and skipped), so a failed
health.json write cannot abort a failover or kill the reconnector.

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
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from Userbot.core.logging_setup import get_logger
from Userbot.core.session_store import SessionStore

if TYPE_CHECKING:
    from Userbot.core.creation_breaker import CreationBreaker

log = get_logger(__name__)

#: Windows only: without O_BINARY the C runtime translates \n to \r\n in files opened via os.open().
_O_BINARY = getattr(os, "O_BINARY", 0)

HEALTH_FILENAME = "health.json"
SCHEMA_VERSION = 1

#: An unchanged snapshot is rewritten at most this often (liveness heartbeat).
HEARTBEAT_INTERVAL_S = 30.0


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class ActiveHealth:
    status: str  # "healthy" | "failed" | "unprobed"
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
    timestamp: str = field(default_factory=_now_iso)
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
    Intended to be called periodically and on significant events (rotation,
    breaker change, startup/shutdown). Cheap to call often: unchanged
    snapshots are skipped (see HEARTBEAT_INTERVAL_S).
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
        self._last_payload: Optional[str] = None  # serialized snapshot WITHOUT timestamp
        self._last_write_monotonic = 0.0

    async def set_reconnector_state(self, consecutive_failures: int, running: bool) -> None:
        """Update reconnector state (called from AccountReconnector) and persist."""
        changed = (consecutive_failures != self._reconnector_failures) or (running != self._reconnector_running)
        self._reconnector_failures = consecutive_failures
        self._reconnector_running = running
        # A real state change is written immediately; repeated identical calls fall under the heartbeat rule.
        await self.update(force=changed)

    async def update(self, force: bool = False) -> None:
        """Write the current health snapshot to health.json.

        Never raises. ``force=True`` bypasses the "unchanged" skip.
        """
        try:
            async with self._lock:
                health_doc = await self._build_doc()
                data = self._to_dict(health_doc)
                payload = json.dumps({k: v for k, v in data.items() if k != "timestamp"}, sort_keys=True)
                age = time.monotonic() - self._last_write_monotonic
                if not force and payload == self._last_payload and age < HEARTBEAT_INTERVAL_S:
                    return
                await self._atomic_write(health_doc)
                self._last_payload = payload
                self._last_write_monotonic = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("[Account%d] health.json update skipped: %s", self._index, exc)

    async def _build_doc(self) -> HealthDoc:
        try:
            doc = await self._store.load()
        except Exception as exc:  # e.g. a corrupt sessions.json must not blind the health file
            log.debug("[Account%d] health: sessions.json unreadable: %s", self._index, exc)
            doc = None
        now_iso = _now_iso()

        active_health = None
        if doc and doc.active:
            active_health = ActiveHealth(
                status=doc.active.status,
                last_probe_ok=doc.active.last_probe_ok,
                slot=doc.active.slot,
            )

        standby_health = None
        if doc and doc.standby:
            standby_health = StandbyHealth(
                status=doc.standby.status,
                last_probe_ok=doc.standby.last_probe_ok,
                slot=doc.standby.slot,
            )
        elif doc:
            standby_health = StandbyHealth(status="missing")

        # Prefer the breaker instance if available (it has the auto-transitioned state).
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

        return HealthDoc(
            schema=SCHEMA_VERSION,
            account_index=self._index,
            timestamp=now_iso,
            active=active_health,
            standby=standby_health,
            rotation_count=doc.rotation_count if doc else 0,
            last_rotation=doc.last_rotation if doc else None,
            breaker=breaker_health,
            consecutive_failures=self._reconnector_failures,
            reconnector_running=self._reconnector_running,
        )

    @staticmethod
    def _to_dict(health_doc: HealthDoc) -> dict:
        data: dict = {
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
        return data

    async def _atomic_write(self, health_doc: HealthDoc) -> None:
        """Atomic write (tmp file → os.replace) in a worker thread.

        No fsync: health.json is regenerated from live state, so durability
        across a power cut is worthless, while an fsync on phone storage is
        slow and wears the flash. Atomicity is kept — readers never see a
        half-written file.
        """
        json_bytes = json.dumps(self._to_dict(health_doc), ensure_ascii=False, indent=2).encode("utf-8")
        await asyncio.to_thread(self._write_blocking, json_bytes)

    def _write_blocking(self, json_bytes: bytes) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_name(f".{self._path.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(json_bytes)
            for attempt in range(5):  # Windows: the target may be briefly held by a reader/AV
                try:
                    os.replace(tmp_path, self._path)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.05 * (attempt + 1))
        except OSError:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        try:
            self._path.chmod(0o600)
        except OSError:
            pass

    async def read(self) -> Optional[HealthDoc]:
        """Read current health.json (for external tools). None if missing/unreadable."""
        def _load():
            return json.loads(self._path.read_text(encoding="utf-8"))

        try:
            raw = await asyncio.to_thread(_load)
            if not isinstance(raw, dict):
                return None

            active = None
            if isinstance(raw.get("active"), dict):
                a = raw["active"]
                active = ActiveHealth(
                    status=a.get("status", "unprobed"),
                    last_probe_ok=a.get("last_probe_ok"),
                    slot=a.get("slot"),
                )

            standby = None
            if isinstance(raw.get("standby"), dict):
                s = raw["standby"]
                standby = StandbyHealth(
                    status=s.get("status", "unprobed"),
                    last_probe_ok=s.get("last_probe_ok"),
                    slot=s.get("slot"),
                )

            breaker = BreakerHealth()
            if isinstance(raw.get("breaker"), dict):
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
        except (OSError, ValueError, TypeError):
            return None


__all__ = [
    "HealthMonitor",
    "HealthDoc",
    "ActiveHealth",
    "StandbyHealth",
    "BreakerHealth",
    "HEALTH_FILENAME",
    "SCHEMA_VERSION",
]
