"""
Userbot/core/session_store.py
════════════════════════════════════════════════════════════════
SessionStore — the ONLY writer of accounts/N/sessions.json.

Stores active/standby session strings, rotation metadata and circuit
breaker state. Mutations are serialized per account (one asyncio.Lock per
store, always taken in the fixed order *coordination lock → store lock*).
Writes are crash-consistent: tmp file (created 0600) in the same dir →
flush → fsync → os.replace → fsync(dir). Mode 0600 from the first byte —
there is no moment when the file exists with wider permissions.

Reads are lock-free: documents are immutable and os.replace is atomic, so a
reader sees either the old or the new file. The cache key is
(mtime_ns, size) taken BEFORE the read, so a concurrent write can never
leave a stale document cached under a fresh key.

All blocking file I/O runs in a worker thread (asyncio.to_thread): fsync on
phone storage can take hundreds of milliseconds and must never stall the
event loop that every account shares.

Schema v1:
{
  "schema": 1,
  "active":   {"slot": "A", "string": "1BJW...", "created_at": "...", "status": "healthy"},
  "standby":  {"slot": "B", "string": "1BJW...", "created_at": "...", "status": "healthy", "last_probe_ok": "..."},
  "rotation_count": 5,
  "last_rotation": "2026-12-02T14:16:30Z",
  "breaker": {"state": "closed", "open_until": null, "failures": 0, "creations_24h": ["..."]}
}

The slot letters A/B only guarantee that active and standby use different
letters; a role swap exchanges the session strings and keeps each role's
letter, so a letter does not identify one physical session.

Backup: whenever the set of session STRINGS changes (not for status/probe/
breaker updates) the previous file is kept as ``sessions.json.bak`` (0600),
because this file is the only place the session strings live and a lost
file means a fresh login (with Telegram's code limits).

2FA credentials are stored separately in account.json.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal, Optional

from Userbot.core.logging_setup import get_logger

log = get_logger(__name__)

#: Windows only: without O_BINARY the C runtime translates \n to \r\n in files opened via os.open().
_O_BINARY = getattr(os, "O_BINARY", 0)

SESSIONS_FILENAME = "sessions.json"
BACKUP_SUFFIX = ".bak"
SCHEMA_VERSION = 1

# Optional OUTER lock for cross-component coordination (e.g. recover() +
# ensure_standby()). Passing it as ``coord_lock=`` makes the store take it
# first and then its own lock — so every write is serialized by the store
# lock whether or not a coord_lock is supplied (the old code skipped the
# store lock when a coord_lock was given, letting two writers interleave).
_coordination_lock = asyncio.Lock()

SlotName = Literal["A", "B"]
SessionStatus = Literal["healthy", "failed", "unprobed"]

#: tmp files older than this are leftovers of a crashed write
_STALE_TMP_AGE_S = 300.0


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


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _copy_breaker(b: BreakerState) -> BreakerState:
    """Defensive copy: BreakerState is frozen but its list is not."""
    return BreakerState(
        state=b.state, open_until=b.open_until, failures=b.failures,
        creations_24h=list(b.creations_24h),
    )


class SessionStore:
    """
    Per-account session store. Reads are lock-free (immutable doc returned
    from cache); writes are serialized by a per-store lock.
    """

    def __init__(self, account_dir: Path, account_index: int) -> None:
        self._path = account_dir / SESSIONS_FILENAME
        self._index = account_index
        self._lock = asyncio.Lock()  # serializes all writers
        self._cached_doc: Optional[SessionsDoc] = None
        self._cached_sig: Optional[tuple[int, int]] = None
        self._tmp_cleaned = False

    # ── Locking ───────────────────────────────────────────────────────────────

    @asynccontextmanager
    async def _write_access(self, coord_lock: Optional[asyncio.Lock] = None):
        """Fixed lock order: coordination lock (if given) → store lock."""
        if coord_lock is not None:
            async with coord_lock:
                async with self._lock:
                    yield
        else:
            async with self._lock:
                yield

    # ── Reading ───────────────────────────────────────────────────────────────

    def _stat_sig(self) -> Optional[tuple[int, int]]:
        try:
            st = self._path.stat()
        except FileNotFoundError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _read_blocking(self) -> tuple[Optional[SessionsDoc], Optional[tuple[int, int]]]:
        """Read + parse sessions.json (blocking). Signature is taken BEFORE the read."""
        sig = self._stat_sig()
        if sig is None:
            return None, None
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None, None
        except json.JSONDecodeError as exc:
            raise ValueError(f"sessions.json contains invalid JSON; original file preserved: {self._path}") from exc
        return self._parse_doc(raw), sig

    async def _read_current(self, *, use_cache: bool = True) -> Optional[SessionsDoc]:
        """Return the current document (cache-validated), or None if there is no file."""
        sig = self._stat_sig()
        if sig is None:
            self._cached_doc, self._cached_sig = None, None
            return None
        if use_cache and self._cached_doc is not None and self._cached_sig == sig:
            return self._cached_doc
        doc, read_sig = await asyncio.to_thread(self._read_blocking)
        self._cached_doc, self._cached_sig = doc, read_sig
        return doc

    # ── Public API ────────────────────────────────────────────────────────────

    async def load(self) -> Optional[SessionsDoc]:
        """
        Load sessions.json, returning a SessionsDoc or None if the file doesn't
        exist. Cached by (mtime_ns, size); reloads on external changes.
        """
        return await self._read_current()

    async def force_reload(self) -> Optional[SessionsDoc]:
        """Bypass the cache and reload from disk."""
        self._cached_doc, self._cached_sig = None, None
        return await self._read_current(use_cache=False)

    async def ensure_exists(self, active_string: str = "", coord_lock: Optional[asyncio.Lock] = None) -> SessionsDoc:
        """
        Ensure sessions.json exists. If not, create a minimal document with
        the provided active_string (if any). If it exists but has no active
        session, fill it with the provided active_string. Returns the document.
        """
        def make(doc: Optional[SessionsDoc]) -> Optional[SessionsDoc]:
            now_iso = _now_iso()
            if doc is not None:
                if active_string and doc.active is None:
                    log.info("[Account%d] Added active session to existing sessions.json", self._index)
                    return SessionsDoc(
                        schema=doc.schema,
                        active=SessionSlot(slot="A", string=active_string, created_at=now_iso,
                                           status="healthy", last_probe_ok=now_iso),
                        standby=doc.standby,
                        rotation_count=doc.rotation_count,
                        last_rotation=doc.last_rotation,
                        breaker=doc.breaker,
                    )
                return None  # unchanged
            log.info("[Account%d] Created initial sessions.json", self._index)
            return SessionsDoc(
                schema=SCHEMA_VERSION,
                active=SessionSlot(slot="A", string=active_string, created_at=now_iso,
                                   status="healthy", last_probe_ok=now_iso) if active_string else None,
                standby=None,
                rotation_count=0,
                last_rotation=None,
                breaker=BreakerState(),
            )

        return await self._mutate(make, coord_lock, allow_missing=True)

    async def swap_roles(
        self,
        *,
        reason: str,
        coord_lock: Optional[asyncio.Lock] = None,
        previous_status: SessionStatus = "failed",
    ) -> SessionsDoc:
        """
        Atomically swap active and standby slots; returns the new document.

        ``previous_status`` is the status given to the session that stops
        being active (default "failed" — the usual reason for a swap is that
        the old active died; pass "healthy"/"unprobed" for a planned swap).
        """
        def make(doc: Optional[SessionsDoc]) -> SessionsDoc:
            if doc is None or doc.active is None or doc.standby is None:
                raise RuntimeError("Cannot swap: both active and standby must exist")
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
                status=previous_status,
                last_probe_ok=None,
            )
            new_doc = SessionsDoc(
                schema=doc.schema,
                active=new_active,
                standby=new_standby,
                rotation_count=doc.rotation_count + 1,
                last_rotation=_now_iso(),
                breaker=doc.breaker,
            )
            log.info("[Account%d] Session rotation: %s (count=%d)", self._index, reason, new_doc.rotation_count)
            return new_doc

        return await self._mutate(make, coord_lock)

    async def set_active(self, string: str, coord_lock: Optional[asyncio.Lock] = None) -> SessionsDoc:
        """
        Set or update the active session string.
        Creates a new doc if none exists, preserving standby if present.

        Raises:
            ValueError: if *string* equals the current STANDBY string — two
                slots must never hold the same authorization key.
        """
        def make(doc: Optional[SessionsDoc]) -> SessionsDoc:
            now_iso = _now_iso()
            if doc is not None and doc.standby is not None and doc.standby.string == string:
                raise ValueError("Cannot set active: the string is identical to the standby session")
            slot = SessionSlot(
                slot=doc.active.slot if (doc is not None and doc.active) else "A",
                string=string, created_at=now_iso, status="healthy", last_probe_ok=now_iso,
            )
            if doc is None:
                new_doc = SessionsDoc(schema=SCHEMA_VERSION, active=slot, standby=None,
                                      rotation_count=0, last_rotation=None, breaker=BreakerState())
            else:
                new_doc = SessionsDoc(schema=doc.schema, active=slot, standby=doc.standby,
                                      rotation_count=doc.rotation_count, last_rotation=doc.last_rotation,
                                      breaker=doc.breaker)
            log.info("[Account%d] Active session set/updated", self._index)
            return new_doc

        return await self._mutate(make, coord_lock, allow_missing=True)

    async def set_standby(self, string: str, coord_lock: Optional[asyncio.Lock] = None) -> SessionsDoc:
        """
        Set or update the standby session string (requires an existing document).

        Raises:
            RuntimeError: no sessions.json yet.
            ValueError: *string* equals the current ACTIVE string.
        """
        def make(doc: Optional[SessionsDoc]) -> SessionsDoc:
            if doc is None:
                raise RuntimeError("Cannot set standby: no sessions.json exists (create the active session first)")
            if doc.active is not None and doc.active.string == string:
                raise ValueError("Cannot set standby: the string is identical to the active session")
            used_slot = doc.active.slot if doc.active else "A"
            standby_slot: SlotName = "B" if used_slot == "A" else "A"
            new_standby = SessionSlot(slot=standby_slot, string=string, created_at=_now_iso(),
                                      status="unprobed", last_probe_ok=None)
            log.info("[Account%d] Standby session set (slot=%s)", self._index, standby_slot)
            return SessionsDoc(schema=doc.schema, active=doc.active, standby=new_standby,
                               rotation_count=doc.rotation_count, last_rotation=doc.last_rotation,
                               breaker=doc.breaker)

        return await self._mutate(make, coord_lock)

    async def clear_standby(self, coord_lock: Optional[asyncio.Lock] = None) -> SessionsDoc:
        """Remove the standby session (e.g. a standby confirmed invalid)."""
        def make(doc: Optional[SessionsDoc]) -> Optional[SessionsDoc]:
            if doc is None:
                raise RuntimeError("Cannot clear standby: no sessions.json exists")
            if doc.standby is None:
                return None
            log.info("[Account%d] Standby session cleared", self._index)
            return SessionsDoc(schema=doc.schema, active=doc.active, standby=None,
                               rotation_count=doc.rotation_count, last_rotation=doc.last_rotation,
                               breaker=doc.breaker)

        return await self._mutate(make, coord_lock)

    async def mark(self, slot: Literal["active", "standby"], status: SessionStatus,
                   coord_lock: Optional[asyncio.Lock] = None) -> SessionsDoc:
        """Mark a slot's status (healthy/failed/unprobed); "healthy" also stamps last_probe_ok."""
        def make(doc: Optional[SessionsDoc]) -> SessionsDoc:
            if doc is None:
                raise RuntimeError("Cannot mark: no sessions.json exists")
            now_iso = _now_iso()
            target = doc.active if slot == "active" else doc.standby
            if target is None:
                raise RuntimeError("No active slot to mark" if slot == "active" else "No standby slot to mark")
            updated = SessionSlot(
                slot=target.slot, string=target.string, created_at=target.created_at, status=status,
                last_probe_ok=now_iso if status == "healthy" else target.last_probe_ok,
            )
            return SessionsDoc(
                schema=doc.schema,
                active=updated if slot == "active" else doc.active,
                standby=updated if slot == "standby" else doc.standby,
                rotation_count=doc.rotation_count,
                last_rotation=doc.last_rotation,
                breaker=doc.breaker,
            )

        return await self._mutate(make, coord_lock)

    async def save_breaker(self, breaker: BreakerState, coord_lock: Optional[asyncio.Lock] = None) -> SessionsDoc:
        """Persist updated breaker state (stored as a private copy)."""
        snapshot = _copy_breaker(breaker)

        def make(doc: Optional[SessionsDoc]) -> SessionsDoc:
            if doc is None:
                raise RuntimeError("Cannot save breaker: no sessions.json exists")
            return SessionsDoc(schema=doc.schema, active=doc.active, standby=doc.standby,
                               rotation_count=doc.rotation_count, last_rotation=doc.last_rotation,
                               breaker=snapshot)

        return await self._mutate(make, coord_lock)

    async def replace_doc(self, doc: SessionsDoc, coord_lock: Optional[asyncio.Lock] = None) -> SessionsDoc:
        """
        Replace the whole document atomically (used by the emergency
        re-login path). Goes through the store lock, the backup rule and the
        cache like every other write — callers must not use ``_atomic_write``.
        """
        def make(_current: Optional[SessionsDoc]) -> SessionsDoc:
            return doc

        return await self._mutate(make, coord_lock, allow_missing=True)

    async def restore_backup(self, coord_lock: Optional[asyncio.Lock] = None) -> SessionsDoc:
        """Restore sessions.json from ``sessions.json.bak`` (validated first).

        For manual recovery when the main file is corrupt (``load()`` refuses
        to touch a corrupt file). Raises FileNotFoundError / ValueError if the
        backup is missing or invalid.
        """
        bak = self._path.with_name(self._path.name + BACKUP_SUFFIX)
        raw = json.loads(await asyncio.to_thread(bak.read_text, "utf-8"))
        doc = self._parse_doc(raw)
        async with self._write_access(coord_lock):
            await self._write_and_cache(doc, previous=None, backup=False)
        log.warning("[Account%d] sessions.json restored from backup", self._index)
        return doc

    # ── Internal ──────────────────────────────────────────────────────────────

    async def _mutate(
        self,
        make: Callable[[Optional[SessionsDoc]], Optional[SessionsDoc]],
        coord_lock: Optional[asyncio.Lock] = None,
        *,
        allow_missing: bool = False,
    ) -> SessionsDoc:
        """Read-modify-write under the write lock. ``make`` returns the new doc
        (or None for "unchanged" → the current doc is returned without a write)."""
        async with self._write_access(coord_lock):
            current = await self._read_current()
            if current is None and not allow_missing:
                new_doc = make(None)  # raises the specific "no sessions.json" error
            else:
                new_doc = make(current)
            if new_doc is None:
                assert current is not None
                return current
            await self._write_and_cache(new_doc, previous=current)
            return new_doc

    async def _write_and_cache(self, doc: SessionsDoc, *, previous: Optional[SessionsDoc], backup: bool = True) -> None:
        keep_backup = backup and previous is not None and self._strings(previous) != self._strings(doc)
        await asyncio.to_thread(self._atomic_write_blocking, doc, keep_backup)
        self._cached_doc, self._cached_sig = doc, self._stat_sig()

    @staticmethod
    def _strings(doc: SessionsDoc) -> tuple[Optional[str], Optional[str]]:
        return (doc.active.string if doc.active else None, doc.standby.string if doc.standby else None)

    def _parse_doc(self, raw: dict) -> SessionsDoc:
        """Validate and parse a sessions.json document without mutating it.

        Session slots are validated strictly (a damaged session string must
        never be silently accepted). The *breaker* section is rate-limit
        bookkeeping only: if it is damaged the section is reset with a
        warning instead of rejecting the whole file — the valid session
        strings must stay usable.
        """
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
            return SessionSlot(slot=slot, string=session_string, created_at=created_at,
                               status=status, last_probe_ok=last_probe_ok)

        def _breaker(breaker_raw) -> BreakerState:
            if not isinstance(breaker_raw, dict):
                raise ValueError("sessions.json: breaker must be an object")
            state = breaker_raw.get("state", "closed")
            if state not in ("closed", "open", "half_open"):
                raise ValueError("sessions.json: invalid breaker.state")
            open_until = _timestamp(breaker_raw.get("open_until"), "breaker.open_until", optional=True)
            failures = breaker_raw.get("failures", 0)
            if isinstance(failures, bool) or not isinstance(failures, int) or failures < 0:
                raise ValueError("sessions.json: breaker.failures must be a non-negative integer")
            creations = breaker_raw.get("creations_24h", [])
            if not isinstance(creations, list):
                raise ValueError("sessions.json: breaker.creations_24h must be an array")
            creations = [_timestamp(item, f"breaker.creations_24h[{i}]") for i, item in enumerate(creations)]
            return BreakerState(state=state, open_until=open_until, failures=failures, creations_24h=creations)

        if not isinstance(raw, dict):
            raise ValueError("sessions.json: root must be a JSON object")
        schema = raw.get("schema", SCHEMA_VERSION)
        if isinstance(schema, bool) or not isinstance(schema, int) or schema != SCHEMA_VERSION:
            raise ValueError(f"sessions.json: unsupported schema version {schema!r}")

        active = _slot(raw.get("active"), "active")
        standby = _slot(raw.get("standby"), "standby")
        if active and standby and active.slot == standby.slot:
            raise ValueError("sessions.json: active and standby must use different slots")

        try:
            breaker = _breaker(raw.get("breaker", {}))
        except ValueError as exc:
            log.warning("[Account%d] %s — breaker state reset to defaults (sessions kept)", self._index, exc)
            breaker = BreakerState()

        rotation_count = raw.get("rotation_count", 0)
        if isinstance(rotation_count, bool) or not isinstance(rotation_count, int) or rotation_count < 0:
            raise ValueError("sessions.json: rotation_count must be a non-negative integer")
        last_rotation = _timestamp(raw.get("last_rotation"), "last_rotation", optional=True)

        return SessionsDoc(schema=schema, active=active, standby=standby,
                           rotation_count=rotation_count, last_rotation=last_rotation, breaker=breaker)

    async def _atomic_write(self, doc: SessionsDoc) -> None:
        """Atomic write WITHOUT locking/cache (compatibility; prefer replace_doc())."""
        await asyncio.to_thread(self._atomic_write_blocking, doc, False)

    def _cleanup_stale_tmp(self) -> None:
        """Delete leftovers of crashed writes (``sessions.json.tmp.*``)."""
        cutoff = time.time() - _STALE_TMP_AGE_S
        try:
            for p in self._path.parent.glob(self._path.name + ".tmp.*"):
                try:
                    if p.stat().st_mtime < cutoff:
                        p.unlink()
                except OSError:
                    pass
        except OSError:
            pass

    def _atomic_write_blocking(self, doc: SessionsDoc, keep_backup: bool) -> None:
        """
        Crash-consistent atomic write (blocking; runs in a worker thread):
        1. serialize  2. tmp file in the same dir created with mode 0600
        3. flush + fsync  4. (optional) refresh sessions.json.bak
        5. os.replace (retried on Windows PermissionError)  6. fsync directory
        """
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if not self._tmp_cleaned:
            self._tmp_cleaned = True
            self._cleanup_stale_tmp()

        tmp_path = self._path.with_name(f"{self._path.name}.tmp.{uuid.uuid4().hex[:8]}")

        data = {
            "schema": doc.schema,
            "rotation_count": doc.rotation_count,
            "last_rotation": doc.last_rotation,
            "breaker": {
                "state": doc.breaker.state,
                "open_until": doc.breaker.open_until,
                "failures": doc.breaker.failures,
                "creations_24h": list(doc.breaker.creations_24h),
            },
        }
        for key, slot in (("active", doc.active), ("standby", doc.standby)):
            if slot:
                data[key] = {
                    "slot": slot.slot, "string": slot.string, "created_at": slot.created_at,
                    "status": slot.status, "last_probe_ok": slot.last_probe_ok,
                }
        json_bytes = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")

        try:
            # O_EXCL + mode 0600: owner-only from the very first byte.
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(json_bytes)
                f.flush()
                os.fsync(f.fileno())
        except OSError as exc:
            log.error("Failed to write temp sessions file: %s", exc)
            self._unlink_quiet(tmp_path)
            raise

        if keep_backup and self._path.exists():
            self._refresh_backup()

        try:
            self._replace_with_retry(tmp_path, self._path)
        except OSError as exc:
            log.error("Failed to replace sessions file: %s", exc)
            self._unlink_quiet(tmp_path)
            raise

        # chmod 0600 stays as a belt-and-braces step for files created by older versions.
        try:
            self._path.chmod(0o600)
        except OSError:
            pass
        self._fsync_dir()

    @staticmethod
    def _unlink_quiet(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def _replace_with_retry(src: Path, dst: Path, attempts: int = 5) -> None:
        """os.replace, retried briefly: on Windows an antivirus/indexer can hold the target."""
        for attempt in range(attempts):
            try:
                os.replace(src, dst)
                return
            except PermissionError:
                if attempt == attempts - 1:
                    raise
                time.sleep(0.05 * (attempt + 1))

    def _refresh_backup(self) -> None:
        """Copy the current file to sessions.json.bak (0600); failures are non-fatal."""
        bak = self._path.with_name(self._path.name + BACKUP_SUFFIX)
        bak_tmp = bak.with_name(bak.name + f".tmp.{uuid.uuid4().hex[:8]}")
        try:
            content = self._path.read_bytes()
            fd = os.open(bak_tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            self._replace_with_retry(bak_tmp, bak)
        except OSError as exc:
            log.warning("[Account%d] Could not refresh sessions.json.bak: %s", self._index, exc)
            self._unlink_quiet(bak_tmp)

    def _fsync_dir(self) -> None:
        """fsync the directory so the rename itself is durable (POSIX only)."""
        if not hasattr(os, "O_DIRECTORY") and os.name == "nt":
            return
        dir_fd = None
        try:
            dir_fd = os.open(self._path.parent, os.O_RDONLY)
            os.fsync(dir_fd)
        except OSError:
            pass
        finally:
            if dir_fd is not None:
                try:
                    os.close(dir_fd)
                except OSError:
                    pass


__all__ = [
    "SessionStore",
    "SessionsDoc",
    "SessionSlot",
    "BreakerState",
    "SCHEMA_VERSION",
    "SESSIONS_FILENAME",
    "BACKUP_SUFFIX",
]
