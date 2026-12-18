"""
Userbot/app/application.py
════════════════════════════════════════════════════════════════
Application lifecycle — was main.py's `_main()` / `main()`.

Startup order:
1. Composition root bootstrap (directories, logging, config, registries)
2. Register file watchers (independent of accounts)
3. Register SIGTERM handler for graceful shutdown (Unix/Docker/Termux)
4. Start all accounts concurrently (all are equal)

Signal handling:
- Ctrl+C  / SIGINT  → Graceful shutdown (normal exit)
- SIGTERM           → Graceful shutdown (Unix supervisors, Docker, Termux)
- SIGBREAK (Windows) → Graceful shutdown (Ctrl+Break)
- CTRL_C_EVENT (Windows) → Graceful shutdown (Ctrl+C in console)

Connection:
- Direct connection only (no proxy support)
- For bypassing restrictions, use system-level VPN
  (WireGuard, OpenVPN, V2Ray) on Termux or Windows

Run (from the repository root):
    python main.py
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import asyncio
import signal
import sys
from pathlib import Path

# Windows signal handling
if sys.platform == "win32":
    try:
        import win32api
        import win32con
    except ImportError:
        win32api = None
        win32con = None

from Userbot.app.composition_root import CompositionRoot
from Userbot.core.logging_setup import get_logger
from Userbot.core.process_lock import acquire_process_lock, release_process_lock
from Userbot.core.watcher import setup_watchers

# v3.1.9: module-level logger for the two call sites below
# (_request_shutdown() and main()) that run outside any account's
# context — SIGTERM/Ctrl+C handling and top-level startup-error
# reporting are process-wide events, not per-account ones. Previously
# both used raw `logging.getLogger(__name__)` (stdlib), which the
# v3.0.12 comments below describe as an intentional move away from
# print() to "the configured logger" — but a stdlib logger created this
# way never gets the `name` key bound into its `extra`, which
# `core/logging_setup.py`'s file sinks require to accept a record at
# all. So those v3.0.12 log calls were, in practice, never written to
# `main.log`, and the INFO-level ones weren't even visible on the
# console (the console's WARNING+ "everything else" sink is the only
# thing that would have caught them). Using this project's own
# get_logger() factory fixes both: the messages now reach main.log,
# and — since they're process-wide, not tied to any single account —
# they correctly have no `account` context and therefore never appear
# in any per-account file, only in main.log and the console.
_log = get_logger(__name__)


class Application:
    """
    Owns one full run of the bot: bootstrap, start every account,
    handle shutdown signals, and clean up on exit.
    """

    def __init__(self, userbot_dir: Path) -> None:
        self.root = CompositionRoot(userbot_dir)
        self._watcher_observer = None

    async def run(self) -> None:
        """Bootstrap and run accounts with fail-closed resource ownership."""
        log = self.root.bootstrap()

        # Do not proceed if the process lock could not be acquired. Contention
        # raises SystemExit in acquire_process_lock; filesystem failures return False.
        if not acquire_process_lock(self.root.paths):
            raise RuntimeError("Unable to acquire TeleWeave process lock; startup aborted")

        tasks: list[asyncio.Task] = []
        try:
            self._watcher_observer = setup_watchers(
                accounts_dir=self.root.paths.accounts,
                account_registry=self.root.account_registry,
                start_account_cb=self.root.start_account,
            )
            log.info("File watchers active.")

            loop = asyncio.get_running_loop()

            def _schedule_shutdown():
                _request_shutdown(loop)

            if sys.platform != "win32":
                loop.add_signal_handler(signal.SIGTERM, _schedule_shutdown)
            elif win32api is not None:
                def _windows_ctrl_handler(ctrl_type):
                    if ctrl_type == win32con.CTRL_BREAK_EVENT:
                        _schedule_shutdown()
                        return True
                    return False
                try:
                    win32api.SetConsoleCtrlHandler(_windows_ctrl_handler, True)
                    log.info("Windows console control handler registered (Ctrl+Break)")
                except Exception as exc:
                    log.warning("Failed to register Windows console control handler: %s", exc)
            else:
                log.info("pywin32 not available; Windows Ctrl+Break handling disabled")

            accounts = list(self.root.account_registry.all())
            for index, account in enumerate(accounts):
                task = asyncio.create_task(
                    self.root.start_account(account),
                    name=f"account{account.index}",
                )
                tasks.append(task)
                if index < len(accounts) - 1:
                    await asyncio.sleep(2.0)

            if tasks:
                await asyncio.gather(*tasks)

        except asyncio.CancelledError:
            log.info("Shutdown requested — cancelling account tasks…")
            raise
        finally:
            # This block also covers cancellation/failure during account
            # creation staggering, not only after gather() has started.
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

            if self._watcher_observer is not None:
                try:
                    self._watcher_observer.stop()
                    await asyncio.to_thread(self._watcher_observer.join, 5.0)
                except Exception as exc:
                    log.warning("Error stopping file watcher: %s", exc)
                finally:
                    self._watcher_observer = None
            release_process_lock()


def _request_shutdown(loop: asyncio.AbstractEventLoop) -> None:
    """
    Schedule cancellation of all running tasks on the given loop.
    Called by the SIGTERM signal handler.
    """
    _log.info("SIGTERM received — initiating graceful shutdown.")
    for task in asyncio.all_tasks(loop):
        task.cancel()


def main() -> None:
    """Entry point — run the async main loop, exit cleanly on Ctrl+C or SIGTERM."""
    userbot_dir = Path(__file__).resolve().parent.parent

    try:
        asyncio.run(Application(userbot_dir).run())
    except KeyboardInterrupt:
        # v3.0.12: log through the configured logger (not print()) so a
        # Ctrl+C shutdown shows up in log files the same way a SIGTERM
        # shutdown already does, instead of only appearing on stdout.
        # v3.1.9: this now actually reaches main.log — see the module-level
        # `_log` comment above for why it previously didn't.
        _log.info("Ctrl+C received — exiting gracefully.")
    except Exception:
        # v3.0.12: a startup/runtime error before this point previously
        # produced a raw traceback with no consistent framing. Log it
        # cleanly through the configured logger, then re-raise so the
        # process still exits non-zero and the full traceback is preserved.
        # v3.1.9: same file-persistence fix as above — a fatal startup
        # error is now actually recoverable from main.log after the fact,
        # not just visible if someone was watching the terminal live.
        _log.exception("Unexpected error — exiting.")
        raise


__all__ = ["Application", "main"]
