"""
Userbot/core/process_lock.py
════════════════════════════════════════════════════════════════
Single-Instance Process Lock

Prevents multiple bot instances from running simultaneously using
file-based locking. This is critical because overlapping processes
using the same session strings cause AuthKeyDuplicatedError (406)
when both try to connect to Telegram.

Lock is automatically released on process death (no stale-pid logic needed).
Called before any client connect in main.py.

POSIX: fcntl.flock(LOCK_EX | LOCK_NB) on data/teleweave.lock
Windows: msvcrt.locking on data/teleweave.lock

Public API:
    acquire_process_lock(paths) → bool
        Returns True if lock acquired, False if another instance holds it.
        Prints informative message and exits on failure.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from Userbot.core.logging_setup import get_logger

log = get_logger(__name__)

LOCK_FILENAME = "teleweave.lock"


def acquire_process_lock(paths) -> bool:
    """
    Acquire an exclusive process lock.

    Args:
        paths: Paths object with .data directory

    Returns:
        True if lock acquired successfully.

    Exits the process (sys.exit(1)) if another instance is running.
    """
    lock_path = paths.data / LOCK_FILENAME
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        # Never truncate before acquiring the OS lock: another process may
        # currently own this file and its diagnostic PID must remain intact.
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        log.error("Failed to prepare lock file %s: %s", lock_path, exc)
        return False

    acquired = False
    try:
        if sys.platform == "win32":
            # Windows byte-range locking needs a byte-sized lock region.
            import msvcrt
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)

            try:
                # Try to lock the first byte (non-blocking)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                acquired = True
            except OSError:
                acquired = False
        else:
            # POSIX: fcntl.flock
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                acquired = False

        if acquired:
            # Write PID and start time only after exclusive ownership is held.
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            pid = os.getpid()
            start_time = time.time()
            os.write(fd, f"{pid}\n{start_time:.0f}\n".encode())
            os.fsync(fd)
            log.info("Process lock acquired (pid=%d)", pid)
            # Keep fd open for the lifetime of the process
            # Store it globally so it doesn't get garbage collected
            _ProcessLockHolder.fd = fd
            _ProcessLockHolder.path = lock_path
            return True
        else:
            # Read existing lock info for helpful error message
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                existing = os.read(fd, 128).decode().strip()
            except OSError:
                existing = "unknown"

            os.close(fd)
            log.error("Another TeleWeave instance is already running (lock held by: %s)", existing)
            print(f"\n[ERROR] Another TeleWeave instance is already running.\n"
                  f"        Lock file: {lock_path}\n"
                  f"        Holder info: {existing}\n"
                  f"        If this is a mistake, delete the lock file and try again.\n",
                  file=sys.stderr)
            sys.exit(1)

    except Exception as exc:
        try:
            os.close(fd)
        except OSError:
            pass
        log.error("Unexpected error acquiring process lock: %s", exc)
        return False


class _ProcessLockHolder:
    """Global holder to keep the lock file descriptor alive."""
    fd: int | None = None
    path: Path | None = None


def release_process_lock() -> None:
    """Release the process lock (called on shutdown)."""
    if _ProcessLockHolder.fd is not None:
        try:
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(_ProcessLockHolder.fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(_ProcessLockHolder.fd, fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            os.close(_ProcessLockHolder.fd)
        except Exception:
            pass
        _ProcessLockHolder.fd = None
        _ProcessLockHolder.path = None
        log.info("Process lock released")


__all__ = ["acquire_process_lock", "release_process_lock"]