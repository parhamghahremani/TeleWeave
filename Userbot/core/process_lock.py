"""
Userbot/core/process_lock.py
════════════════════════════════════════════════════════════════
Single-Instance Process Lock

Prevents multiple bot instances from running simultaneously using
file-based locking. This is critical because overlapping processes
using the same session strings cause AuthKeyDuplicatedError (406)
when both try to connect to Telegram.

The lock is held by the OPERATING SYSTEM on an open file descriptor, so it
is released automatically when the process dies — there is no stale-pid
logic and NO reason to delete the lock file by hand. (Deleting it while
another instance runs lets a second instance create a new file and lock
that one: two instances, i.e. exactly the AUTH_KEY_DUPLICATED this lock
exists to prevent.)
Called before any client connect in main.py.

POSIX:   fcntl.flock(LOCK_EX | LOCK_NB) on data/teleweave.lock
Windows: msvcrt.locking on data/teleweave.lock

Some file systems do not support these locks at all (typically shared
storage such as /sdcard on Termux/Android, some network mounts). That is
NOT the same as "another instance is running": the two cases are told apart
by the error (a would-block/access error means "held"; anything else means
"unsupported"). On an unsupported file system the lock degrades to a
best-effort PID-file check (is the PID recorded in the file still alive?)
and a warning is logged — put ``data/`` on internal storage for real protection.

Public API:
    acquire_process_lock(paths) → bool
        True: lock acquired (or degraded to the PID check with a warning).
        False: the lock file could not be prepared/used at all.
        Prints an informative message and exits (code 1) if another
        instance holds the lock.
    release_process_lock() → None
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import errno
import os
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

from Userbot.core.logging_setup import get_logger

if TYPE_CHECKING:
    from Userbot.config.models import Paths

log = get_logger(__name__)

#: Windows only: without O_BINARY the C runtime translates \n to \r\n in files opened via os.open().
_O_BINARY = getattr(os, "O_BINARY", 0)

LOCK_FILENAME = "teleweave.lock"

#: errno values that mean "somebody else holds the lock" (as opposed to
#: "this file system cannot lock"): EAGAIN/EWOULDBLOCK (flock), EACCES and
#: EDEADLK (msvcrt.locking on a region locked by another process).
_HELD_ERRNOS = {errno.EAGAIN, errno.EACCES, errno.EDEADLK, getattr(errno, "EWOULDBLOCK", errno.EAGAIN)}


class _ProcessLockHolder:
    """Global holder to keep the lock file descriptor alive."""
    fd: int | None = None
    path: Path | None = None


class _LockHeld(Exception):
    """Internal: another process owns the lock."""


class _LockUnsupported(Exception):
    """Internal: this file system cannot take OS-level locks."""


def _try_os_lock(fd: int) -> None:
    """Take the exclusive non-blocking lock; raise _LockHeld / _LockUnsupported."""
    try:
        if sys.platform == "win32":
            import msvcrt
            # Windows byte-range locking needs a byte-sized lock region.
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in _HELD_ERRNOS or isinstance(exc, BlockingIOError):
            raise _LockHeld from exc
        raise _LockUnsupported(f"{type(exc).__name__}: {exc}") from exc


def _pid_alive(pid: int) -> bool:
    """Best-effort liveness check (POSIX). Unknown → False (never blocks startup)."""
    if pid <= 0 or pid == os.getpid() or sys.platform == "win32":
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    except OSError:
        return False
    return True


def _read_holder_info(fd: int) -> str:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        return os.read(fd, 128).decode(errors="replace").strip() or "unknown"
    except OSError:
        return "unknown"


def _write_own_info(fd: int) -> None:
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, f"{os.getpid()}\n{time.time():.0f}\n".encode())
    os.fsync(fd)


def _exit_already_running(lock_path: Path, existing: str, *, degraded: bool) -> None:
    if degraded:
        hint = ("        This file system does not support file locks, so the check is based on\n"
                "        the PID in the lock file. If that process is really gone (stale file\n"
                "        after a crash/reboot), delete the lock file and try again.\n")
    else:
        hint = ("        The lock is released automatically when that process exits — do NOT\n"
                "        delete the lock file. Stop the other instance first (check running\n"
                "        processes), then try again.\n")
    log.error("Another TeleWeave instance is already running (lock held by: %s)", existing)
    print(f"\n[ERROR] Another TeleWeave instance is already running.\n"
          f"        Lock file: {lock_path}\n"
          f"        Holder info: {existing}\n"
          f"{hint}",
          file=sys.stderr)
    sys.exit(1)


def acquire_process_lock(paths: "Paths") -> bool:
    """
    Acquire an exclusive process lock.

    Args:
        paths: Paths object with .data directory

    Returns:
        True if the lock was acquired (or, on a file system without lock
        support, the PID-file fallback passed with a warning).
        False if the lock file could not be prepared or used.

    Exits the process (sys.exit(1)) if another instance is running.
    """
    lock_path = paths.data / LOCK_FILENAME
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        # Never truncate before acquiring the OS lock: another process may
        # currently own this file and its diagnostic PID must remain intact.
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | _O_BINARY, 0o600)
    except OSError as exc:
        log.error("Failed to prepare lock file %s: %s", lock_path, exc)
        return False

    try:
        try:
            _try_os_lock(fd)
        except _LockHeld:
            existing = _read_holder_info(fd)
            os.close(fd)
            fd = -1
            _exit_already_running(lock_path, existing, degraded=False)
        except _LockUnsupported as why:
            # Degraded mode: PID-file check only.
            existing = _read_holder_info(fd)
            try:
                other = int(existing.split()[0])
            except (ValueError, IndexError):
                other = 0
            if _pid_alive(other):
                os.close(fd)
                fd = -1
                _exit_already_running(lock_path, existing, degraded=True)
            log.warning(
                "File locking is not supported at %s (%s) — single-instance protection is "
                "limited to a PID check. Keep data/ on internal storage for full protection.",
                lock_path, why,
            )

        # Write PID and start time only after ownership was established.
        _write_own_info(fd)
        log.info("Process lock acquired (pid=%d)", os.getpid())
        # Keep fd open for the lifetime of the process (module-global so it is never garbage collected).
        _ProcessLockHolder.fd = fd
        _ProcessLockHolder.path = lock_path
        return True

    except SystemExit:
        raise
    except Exception as exc:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        log.error("Unexpected error acquiring process lock: %s", exc)
        return False


def release_process_lock() -> None:
    """Release the process lock (called on shutdown). The lock file itself is kept."""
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
