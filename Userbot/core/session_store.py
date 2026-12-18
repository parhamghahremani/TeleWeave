"""
Userbot/core/session_store.py
════════════════════════════════════════════════════════════════
SessionStore — the ONLY writer of accounts/N/sessions.json.

Stores active/standby session strings, rotation metadata, circuit breaker
state. All mutations are serialized per-account via asyncio.Lock.
Writes are crash-consistent: tmp file in same dir → flush →
fsync → os.replace → fsync(dir). Mode 0600.

Schema v1:
{
  "schema": 1,
  "active":   {"slot": "A", "string": "1BJW...", "created_at": "...", "status": "healthy"},
  "standby":  {"slot": "B", "string": "1BJW...", "created_at": "...", "status": "healthy", "last_probe_ok": "..."},
  "rotation_count": 5,
  "last_rotation": "2026-12-02T14:16:30Z",
  "breaker": {"state": "closed", "open_until": null, "failures": 0, "creations_24h": ["..."]}
}

Slots are symmetric (active/standby swap roles via single field flip).

2FA credentials are stored separately in account.json; encrypted values are
preferred and legacy plaintext values remain readable for migration.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional

from Userbot.core.logging_setup import get_logger

log = get_logger(__name__)

SESSIONS_FILENAME = "sessions.json"
SCHEMA_VERSION = 1

# Module-level lock for cross-SessionStore coordination (e.g., recover + ensure_standby)
# Prevents race conditions when multiple operations try to write sessions.json simultaneously.
_coordination_lock = asyncio.Lock()

SlotName = Literal["A", "B"]
SessionStatus = Literal["healthy", "failed", "unprobed"]


@dataclass(frozen=True, slots=True)
class SessionSlot:
    """One session string with metadata."""
    slot: SlotName
    string: str
    created_at: str  # ISO 8601 UTC
    status: SessionStatus = "unprobed"
    last_probe_ok: Optional[str] = None  # ISO 8601 UTC


@dataclass(frozen=True, slots=True)
class BreakerState:
    """Circuit breaker state persisted in sessions.json."""
    state: Literal["closed", "open", "half_open"] = "closed"
    open_until: Optional[str] = None  # ISO 8601 UTC
    failures: int = 0
    creations_24h: list[str] = field(default_factory=list)  # ISO 8601 UTC timestamps


@dataclass(frozen=True, slots=True)
class SessionsDoc:
    """Full sessions.json document."""
    schema: int = SCHEMA_VERSION
    active: Optional[SessionSlot] = None
    standby: Optional[SessionSlot] = None
    rotation_count: int = 0
    last_rotation: Optional[str] = None
    breaker: BreakerState = field(default_factory=BreakerState)


class SessionStore:
    """
    Per-account session store. Reads are lock-free (immutable doc returned
    from cache). Writes are serialized via a write lock. A read lock allows
    concurrent read operations while preventing reads during writes.
    """

    def __init__(self, account_dir: Path, account_index: int) -> None:
        self._path = account_dir / SESSIONS_FILENAME
        self._index = account_index
        # Read-write lock pattern: multiple readers OR single writer
        self._read_lock = asyncio.Lock()  # protects _readers count
        self._write_lock = asyncio.Lock()  # exclusive write access
        self._readers = 0  # number of active readers
        self._cached_doc: Optional[SessionsDoc] = None
        self._cached_mtime: float = 0.0

    async def _acquire_read(self) -> None:
        """Acquire read access (multiple concurrent readers allowed)."""
        async with self._read_lock:
            self._readers += 1
            if self._readers == 1:
                # First reader blocks writers. If cancellation arrives while
                # waiting, roll the reader count back before releasing the
                # bookkeeping lock; the writer's lock remains untouched.
                try:
                    await self._write_lock.acquire()
                except BaseException:
                    self._readers -= 1
                    raise

    async def _release_read(self) -> None:
        """Release read access."""
        async with self._read_lock:
            self._readers -= 1
            if self._readers == 0:
                self._write_lock.release()

    async def _acquire_write(self) -> None:
        """Acquire exclusive write access."""
        await self._write_lock.acquire()

    def _release_write(self) -> None:
        """Release exclusive write access."""
        self._write_lock.release()

    # ── Public API ────────────────────────────────────────────────────────────

    async def load(self) -> Optional[SessionsDoc]:
        """
        Load sessions.json, returning a SessionsDoc or None if file doesn't exist.
        Caches result by mtime; reloads on external changes.
        Uses read lock for concurrent read access.
        """
        await self._acquire_read()
        try:
            try:
                stat = self._path.stat()
                if stat.st_mtime == self._cached_mtime and self._cached_doc is not None:
                    return self._cached_doc
            except FileNotFoundError:
                self._cached_doc = None
                self._cached_mtime = 0.0
                return None

            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                self._cached_doc = None
                self._cached_mtime = 0.0
                return None
            except json.JSONDecodeError as exc:
                raise ValueError(f"sessions.json contains invalid JSON; original file preserved: {self._path}") from exc

            doc = self._parse_doc(raw)
            self._cached_doc = doc
            try:
                self._cached_mtime = self._path.stat().st_mtime
            except OSError:
                self._cached_mtime = 0.0
            return doc
        finally:
            # A second cancellation during cleanup must not leak the reader count.
            await asyncio.shield(self._release_read())

    async def ensure_exists(self, active_string: str = "", coord_lock: asyncio.Lock = None) -> SessionsDoc:
        """
        Ensure sessions.json exists. If not, create a minimal document with
        the provided active_string (if any). If exists but active is missing,
        update it with the provided active_string. Returns the document.

        If coord_lock is provided, acquires it first to coordinate with other SessionStore operations.
        """
        if coord_lock is not None:
            async with coord_lock:
                return await self._ensure_exists_internal(active_string)
        else:
            await self._acquire_write()
            try:
                return await self._ensure_exists_internal(active_string)
            finally:
                self._release_write()

    async def _ensure_exists_internal(self, active_string: str = "") -> SessionsDoc:
        """Internal implementation without locking. Assumes write lock is already held."""
        # Read directly without calling load() to avoid deadlock (we hold write lock)
        doc = None
        try:
            stat = self._path.stat()
            if stat.st_mtime == self._cached_mtime and self._cached_doc is not None:
                doc = self._cached_doc
            else:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                doc = self._parse_doc(raw)
                self._cached_doc = doc
                self._cached_mtime = stat.st_mtime
        except FileNotFoundError:
            doc = None
        except json.JSONDecodeError as exc:
            raise ValueError(f"sessions.json contains invalid JSON; original file preserved: {self._path}") from exc

        if doc is not None:
            # If we have an active_string and doc has no active session, update it
            if active_string and doc.active is None:
                now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                new_doc = SessionsDoc(
                    schema=doc.schema,
                    active=SessionSlot(
                        slot="A",
                        string=active_string,
                        created_at=now_iso,
                        status="healthy",
                        last_probe_ok=now_iso,
                    ),
                    standby=doc.standby,
                    rotation_count=doc.rotation_count,
                    last_rotation=doc.last_rotation,
                    breaker=doc.breaker,
                )
                await self._atomic_write(new_doc)
                self._cached_doc = new_doc
                self._cached_mtime = self._path.stat().st_mtime
                log.info("[Account%d] Added active session to existing sessions.json", self._index)
                return new_doc
            return doc

        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        new_doc = SessionsDoc(
            schema=SCHEMA_VERSION,
            active=SessionSlot(
                slot="A",
                string=active_string,
                created_at=now_iso,
                status="healthy",
                last_probe_ok=now_iso,
            ) if active_string else None,
            standby=None,
            rotation_count=0,
            last_rotation=None,
            breaker=BreakerState(),
        )
        await self._atomic_write(new_doc)
        self._cached_doc = new_doc
        self._cached_mtime = self._path.stat().st_mtime
        log.info("[Account%d] Created initial sessions.json", self._index)
        return new_doc

    async def force_reload(self) -> Optional[SessionsDoc]:
        """Bypass cache and reload from disk."""
        # Direct read without calling load() to avoid deadlock (we hold write lock)
        await self._acquire_write()
        try:
            self._cached_doc = None
            self._cached_mtime = 0.0
            # Read directly
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return None
            except json.JSONDecodeError as exc:
                raise ValueError(f"sessions.json contains invalid JSON; original file preserved: {self._path}") from exc
            doc = self._parse_doc(raw)
            self._cached_doc = doc
            try:
                self._cached_mtime = self._path.stat().st_mtime
            except OSError:
                self._cached_mtime = 0.0
            return doc
        finally:
            self._release_write()

    async def swap_roles(self, *, reason: str, coord_lock: asyncio.Lock = None) -> SessionsDoc:
        """
        Atomically swap active and standby slots.
        Returns the new document. Logs the rotation with reason.

        If coord_lock is provided, acquires it first to coordinate with other SessionStore operations
        from different components (e.g., recover() and ensure_standby()).
        """
        if coord_lock is not None:
            async with coord_lock:
                return await self._swap_roles_internal(reason)
        else:
            await self._acquire_write()
            try:
                return await self._swap_roles_internal(reason)
            finally:
                self._release_write()

    async def _swap_roles_internal(self, reason: str) -> SessionsDoc:
        """Internal implementation without locking. Reads directly to avoid deadlock (write lock held)."""
        # Read directly without calling load() to avoid deadlock (we hold write lock)
        doc = None
        try:
            stat = self._path.stat()
            if stat.st_mtime == self._cached_mtime and self._cached_doc is not None:
                doc = self._cached_doc
            else:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                doc = self._parse_doc(raw)
                self._cached_doc = doc
                self._cached_mtime = stat.st_mtime
        except FileNotFoundError:
            doc = None
        except json.JSONDecodeError as exc:
            raise ValueError(f"sessions.json contains invalid JSON; original file preserved: {self._path}") from exc

        if doc is None or doc.active is None or doc.standby is None:
            raise RuntimeError("Cannot swap: both active and standby must exist")

        # Create new slots with swapped roles
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

        new_active = SessionSlot(
            slot=doc.active.slot,
            string=doc.standby.string,
            created_at=doc.standby.created_at,
            status="healthy",
            last_probe_ok=None,
        )
        new_standby = SessionSlot(
            slot=doc.standby.slot,
            string=doc.active.string,
            created_at=doc.active.created_at,
            status="failed",  # the old active is now failed
            last_probe_ok=None,
        )

        new_doc = SessionsDoc(
            schema=doc.schema,
            active=new_active,
            standby=new_standby,
            rotation_count=doc.rotation_count + 1,
            last_rotation=now_iso,
            breaker=doc.breaker,
        )

        await self._atomic_write(new_doc)
        self._cached_doc = new_doc
        self._cached_mtime = self._path.stat().st_mtime

        log.info(
            "[Account%d] Session rotation: %s (count=%d)",
            self._index, reason, new_doc.rotation_count,
        )
        return new_doc

    async def set_active(self, string: str, coord_lock: asyncio.Lock = None) -> SessionsDoc:
        """
        Set or update the active session string.
        Creates new doc if none exists, preserving standby if present.
        If coord_lock is provided, acquires it first to coordinate with other SessionStore operations.
        """
        if coord_lock is not None:
            async with coord_lock:
                return await self._set_active_internal(string)
        else:
            await self._acquire_write()
            try:
                return await self._set_active_internal(string)
            finally:
                self._release_write()

    async def _set_active_internal(self, string: str) -> SessionsDoc:
        """Internal implementation without locking. Reads directly to avoid deadlock (write lock held)."""
        # Read directly without calling load() to avoid deadlock (we hold write lock)
        doc = None
        try:
            stat = self._path.stat()
            if stat.st_mtime == self._cached_mtime and self._cached_doc is not None:
                doc = self._cached_doc
            else:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                doc = self._parse_doc(raw)
                self._cached_doc = doc
                self._cached_mtime = stat.st_mtime
        except FileNotFoundError:
            doc = None
        except json.JSONDecodeError as exc:
            raise ValueError(f"sessions.json contains invalid JSON; original file preserved: {self._path}") from exc

        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

        if doc is None:
            new_doc = SessionsDoc(
                schema=SCHEMA_VERSION,
                active=SessionSlot(
                    slot="A",
                    string=string,
                    created_at=now_iso,
                    status="healthy",
                    last_probe_ok=now_iso,
                ),
                standby=None,
                rotation_count=0,
                last_rotation=None,
                breaker=BreakerState(),
            )
        else:
            new_doc = SessionsDoc(
                schema=doc.schema,
                active=SessionSlot(
                    slot=doc.active.slot if doc.active else "A",
                    string=string,
                    created_at=now_iso,
                    status="healthy",
                    last_probe_ok=now_iso,
                ),
                standby=doc.standby,
                rotation_count=doc.rotation_count,
                last_rotation=doc.last_rotation,
                breaker=doc.breaker,
            )

        await self._atomic_write(new_doc)
        self._cached_doc = new_doc
        self._cached_mtime = self._path.stat().st_mtime

        log.info("[Account%d] Active session set/updated", self._index)
        return new_doc

    async def set_standby(self, string: str, coord_lock: asyncio.Lock = None) -> SessionsDoc:
        """
        Set or update the standby session string.
        Creates new doc if none exists, preserving active if present.
        If coord_lock is provided, acquires it first to coordinate with other SessionStore operations.
        """
        if coord_lock is not None:
            async with coord_lock:
                return await self._set_standby_internal(string)
        else:
            await self._acquire_write()
            try:
                return await self._set_standby_internal(string)
            finally:
                self._release_write()

    async def _set_standby_internal(self, string: str) -> SessionsDoc:
        """Internal implementation without locking. Reads directly to avoid deadlock (write lock held)."""
        # Read directly without calling load() to avoid deadlock (we hold write lock)
        doc = None
        try:
            stat = self._path.stat()
            if stat.st_mtime == self._cached_mtime and self._cached_doc is not None:
                doc = self._cached_doc
            else:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                doc = self._parse_doc(raw)
                self._cached_doc = doc
                self._cached_mtime = stat.st_mtime
        except FileNotFoundError:
            doc = None
        except json.JSONDecodeError as exc:
            raise ValueError(f"sessions.json contains invalid JSON; original file preserved: {self._path}") from exc

        if doc is None:
            # First time - create active from the running session string?
            # This is called after manual creation; we'll set standby only.
            raise RuntimeError("Cannot set standby: no active session exists (call load first)")

        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

        # Determine which slot to use for standby
        used_slot = doc.active.slot if doc.active else "A"
        standby_slot: SlotName = "B" if used_slot == "A" else "A"

        new_standby = SessionSlot(
            slot=standby_slot,
            string=string,
            created_at=now_iso,
            status="unprobed",
            last_probe_ok=None,
        )

        new_doc = SessionsDoc(
            schema=doc.schema,
            active=doc.active,
            standby=new_standby,
            rotation_count=doc.rotation_count,
            last_rotation=doc.last_rotation,
            breaker=doc.breaker,
        )

        await self._atomic_write(new_doc)
        self._cached_doc = new_doc
        self._cached_mtime = self._path.stat().st_mtime

        log.info("[Account%d] Standby session set (slot=%s)", self._index, standby_slot)
        return new_doc

    async def mark(self, slot: Literal["active", "standby"], status: SessionStatus, coord_lock: asyncio.Lock = None) -> SessionsDoc:
        """Mark a slot's status (healthy/failed/unprobed)."""
        if coord_lock is not None:
            async with coord_lock:
                return await self._mark_internal(slot, status)
        else:
            await self._acquire_write()
            try:
                return await self._mark_internal(slot, status)
            finally:
                self._release_write()

    async def _mark_internal(self, slot: Literal["active", "standby"], status: SessionStatus) -> SessionsDoc:
        """Internal implementation without locking. Reads directly to avoid deadlock (write lock held)."""
        # Read directly without calling load() to avoid deadlock (we hold write lock)
        doc = None
        try:
            stat = self._path.stat()
            if stat.st_mtime == self._cached_mtime and self._cached_doc is not None:
                doc = self._cached_doc
            else:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                doc = self._parse_doc(raw)
                self._cached_doc = doc
                self._cached_mtime = stat.st_mtime
        except FileNotFoundError:
            doc = None
        except json.JSONDecodeError as exc:
            raise ValueError(f"sessions.json contains invalid JSON; original file preserved: {self._path}") from exc

        if doc is None:
            raise RuntimeError("Cannot mark: no sessions.json exists")

        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

        if slot == "active":
            if doc.active is None:
                raise RuntimeError("No active slot to mark")
            new_active = SessionSlot(
                slot=doc.active.slot,
                string=doc.active.string,
                created_at=doc.active.created_at,
                status=status,
                last_probe_ok=doc.active.last_probe_ok,
            )
            new_standby = doc.standby
        else:
            if doc.standby is None:
                raise RuntimeError("No standby slot to mark")
            new_standby = SessionSlot(
                slot=doc.standby.slot,
                string=doc.standby.string,
                created_at=doc.standby.created_at,
                status=status,
                last_probe_ok=doc.standby.last_probe_ok,
            )
            new_active = doc.active

        # Update last_probe_ok if status is healthy
        if status == "healthy":
            if slot == "active":
                new_active = SessionSlot(
                    slot=new_active.slot,
                    string=new_active.string,
                    created_at=new_active.created_at,
                    status="healthy",
                    last_probe_ok=now_iso,
                )
            else:
                new_standby = SessionSlot(
                    slot=new_standby.slot,
                    string=new_standby.string,
                    created_at=new_standby.created_at,
                    status="healthy",
                    last_probe_ok=now_iso,
                )

        new_doc = SessionsDoc(
            schema=doc.schema,
            active=new_active,
            standby=new_standby,
            rotation_count=doc.rotation_count,
            last_rotation=doc.last_rotation,
            breaker=doc.breaker,
        )

        await self._atomic_write(new_doc)
        self._cached_doc = new_doc
        self._cached_mtime = self._path.stat().st_mtime

        return new_doc

    async def save_breaker(self, breaker: BreakerState, coord_lock: asyncio.Lock = None) -> SessionsDoc:
        """Persist updated breaker state."""
        if coord_lock is not None:
            async with coord_lock:
                return await self._save_breaker_internal(breaker)
        else:
            await self._acquire_write()
            try:
                return await self._save_breaker_internal(breaker)
            finally:
                self._release_write()

    async def _save_breaker_internal(self, breaker: BreakerState) -> SessionsDoc:
        """Internal implementation without locking. Reads directly to avoid deadlock (write lock held)."""
        # Read directly without calling load() to avoid deadlock (we hold write lock)
        doc = None
        try:
            stat = self._path.stat()
            if stat.st_mtime == self._cached_mtime and self._cached_doc is not None:
                doc = self._cached_doc
            else:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                doc = self._parse_doc(raw)
                self._cached_doc = doc
                self._cached_mtime = stat.st_mtime
        except FileNotFoundError:
            doc = None
        except json.JSONDecodeError as exc:
            raise ValueError(f"sessions.json contains invalid JSON; original file preserved: {self._path}") from exc

        if doc is None:
            raise RuntimeError("Cannot save breaker: no sessions.json exists")

        new_doc = SessionsDoc(
            schema=doc.schema,
            active=doc.active,
            standby=doc.standby,
            rotation_count=doc.rotation_count,
            last_rotation=doc.last_rotation,
            breaker=breaker,
        )

        await self._atomic_write(new_doc)
        self._cached_doc = new_doc
        self._cached_mtime = self._path.stat().st_mtime

        return new_doc


    # ── Internal ──────────────────────────────────────────────────────────────

    def _parse_doc(self, raw: dict) -> SessionsDoc:
        """Validate and parse a sessions.json document without mutating it."""
        def _timestamp(value, field_name: str, *, optional: bool = False):
            if value is None and optional:
                return None
            if not isinstance(value, str) or not value:
                raise ValueError(f"sessions.json: {field_name} must be a non-empty ISO timestamp")
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"sessions.json: invalid timestamp in {field_name}") from exc
            if parsed.tzinfo is None:
                raise ValueError(f"sessions.json: {field_name} must include a timezone")
            return value

        def _slot(value, field_name: str):
            if value is None:
                return None
            if not isinstance(value, dict):
                raise ValueError(f"sessions.json: {field_name} must be an object or null")
            slot = value.get("slot")
            session_string = value.get("string")
            status = value.get("status", "unprobed")
            if slot not in ("A", "B"):
                raise ValueError(f"sessions.json: {field_name}.slot must be 'A' or 'B'")
            if not isinstance(session_string, str) or not session_string.strip():
                raise ValueError(f"sessions.json: {field_name}.string must be a non-empty string")
            if status not in ("healthy", "failed", "unprobed"):
                raise ValueError(f"sessions.json: invalid {field_name}.status")
            created_at = _timestamp(value.get("created_at"), f"{field_name}.created_at")
            last_probe_ok = _timestamp(value.get("last_probe_ok"), f"{field_name}.last_probe_ok", optional=True)
            return SessionSlot(
                slot=slot,
                string=session_string,
                created_at=created_at,
                status=status,
                last_probe_ok=last_probe_ok,
            )

        if not isinstance(raw, dict):
            raise ValueError("sessions.json: root must be a JSON object")
        schema = raw.get("schema", SCHEMA_VERSION)
        if isinstance(schema, bool) or not isinstance(schema, int) or schema != SCHEMA_VERSION:
            raise ValueError(f"sessions.json: unsupported schema version {schema!r}")

        active = _slot(raw.get("active"), "active")
        standby = _slot(raw.get("standby"), "standby")
        if active and standby and active.slot == standby.slot:
            raise ValueError("sessions.json: active and standby must use different slots")

        breaker_raw = raw.get("breaker", {})
        if not isinstance(breaker_raw, dict):
            raise ValueError("sessions.json: breaker must be an object")
        breaker_state = breaker_raw.get("state", "closed")
        if breaker_state not in ("closed", "open", "half_open"):
            raise ValueError("sessions.json: invalid breaker.state")
        open_until = _timestamp(breaker_raw.get("open_until"), "breaker.open_until", optional=True)
        failures = breaker_raw.get("failures", 0)
        if isinstance(failures, bool) or not isinstance(failures, int) or failures < 0:
            raise ValueError("sessions.json: breaker.failures must be a non-negative integer")
        creations = breaker_raw.get("creations_24h", [])
        if not isinstance(creations, list):
            raise ValueError("sessions.json: breaker.creations_24h must be an array")
        creations = [_timestamp(item, f"breaker.creations_24h[{i}]") for i, item in enumerate(creations)]

        rotation_count = raw.get("rotation_count", 0)
        if isinstance(rotation_count, bool) or not isinstance(rotation_count, int) or rotation_count < 0:
            raise ValueError("sessions.json: rotation_count must be a non-negative integer")
        last_rotation = _timestamp(raw.get("last_rotation"), "last_rotation", optional=True)

        return SessionsDoc(
            schema=schema,
            active=active,
            standby=standby,
            rotation_count=rotation_count,
            last_rotation=last_rotation,
            breaker=BreakerState(
                state=breaker_state,
                open_until=open_until,
                failures=failures,
                creations_24h=creations,
            ),
        )

    async def _atomic_write(self, doc: SessionsDoc) -> None:
        """
        Crash-consistent atomic write:
        1. Serialize to JSON
        2. Write to temp file in same directory (unique name to avoid collisions)
        3. flush + fsync
        4. os.replace (atomic on POSIX, same-volume on Windows)
        5. fsync directory (POSIX)
        6. chmod 0600
        """
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # Use unique temp file name to avoid collisions with concurrent processes
        import uuid
        tmp_path = self._path.with_suffix(f".json.tmp.{uuid.uuid4().hex[:8]}")

        # Serialize
        data = {
            "schema": doc.schema,
            "rotation_count": doc.rotation_count,
            "last_rotation": doc.last_rotation,
            "breaker": {
                "state": doc.breaker.state,
                "open_until": doc.breaker.open_until,
                "failures": doc.breaker.failures,
                "creations_24h": doc.breaker.creations_24h,
            },
        }

        if doc.active:
            data["active"] = {
                "slot": doc.active.slot,
                "string": doc.active.string,
                "created_at": doc.active.created_at,
                "status": doc.active.status,
                "last_probe_ok": doc.active.last_probe_ok,
            }
        if doc.standby:
            data["standby"] = {
                "slot": doc.standby.slot,
                "string": doc.standby.string,
                "created_at": doc.standby.created_at,
                "status": doc.standby.status,
                "last_probe_ok": doc.standby.last_probe_ok,
            }

        # Write temp file
        json_bytes = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        try:
            with open(tmp_path, "wb") as f:
                f.write(json_bytes)
                f.flush()
                os.fsync(f.fileno())
        except OSError as exc:
            log.error("Failed to write temp sessions file: %s", exc)
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        # Atomic replace
        try:
            os.replace(tmp_path, self._path)
        except OSError as exc:
            log.error("Failed to replace sessions file: %s", exc)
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


__all__ = [
    "SessionStore",
    "SessionsDoc",
    "SessionSlot",
    "BreakerState",
    "SCHEMA_VERSION",
    "SESSIONS_FILENAME",
]