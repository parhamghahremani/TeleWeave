"""
Userbot/core/registry.py
════════════════════════════════════════════════════════════════
Application-scoped registries: AccountRegistry and AccountLoaderRegistry.

Both are intentionally *application*-scoped (shared across every
running account). The composition root builds exactly one instance of
each at startup and passes references down through constructors (see
core/context.py's ModuleContext, and app/composition_root.py) instead
of a module-level Service Locator. No other module should construct or
import a global instance of either class.

AccountLoaderRegistry is genuinely cross-account: `system.py`'s `.stats`
command reports connected-account counts and total loaded-module counts
*across every running account*, not just the one it was invoked from.
That's why every Module receives the same shared registry instance
rather than "just its own loader".

Thread safety: both registries are mutated on the event-loop thread but
READ from other threads too (the watchdog observer thread in
core/watcher.py reads AccountRegistry). Every access therefore takes the
lock — a read without it can fail with "dictionary changed size during
iteration" while the loop thread adds or removes an account.
════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING

from Userbot.config.models import AccountConfig
from Userbot.core.exceptions import LoaderNotFoundError

if TYPE_CHECKING:
    from Userbot.core.loader import AccountLoader


#: Monotonic timestamp of process start-up (this module is never hot-reloaded).
PROCESS_STARTED_AT: float = time.monotonic()


# ── Account registry ──────────────────────────────────────────────────────────

class AccountRegistry:
    """
    Thread-safe collection of every configured `AccountConfig`, keyed by
    account index. Populated at startup from `config.loader.discover_accounts()`
    and mutated at runtime as accounts are added/removed via the in-chat
    account-management flows.
    """

    def __init__(self, initial: list[AccountConfig] | None = None) -> None:
        self._by_index: dict[int, AccountConfig] = {a.index: a for a in (initial or [])}
        self._lock = threading.Lock()

    def add(self, account: AccountConfig) -> None:
        """Register a newly provisioned account (replaces an existing entry with the same index)."""
        with self._lock:
            self._by_index[account.index] = account

    def remove(self, index: int) -> AccountConfig | None:
        """Remove an account by index, returning it if it existed."""
        with self._lock:
            return self._by_index.pop(index, None)

    def get(self, index: int) -> AccountConfig | None:
        """Return the AccountConfig for *index*, or ``None`` if not registered."""
        with self._lock:
            return self._by_index.get(index)

    def find(self, index: int) -> AccountConfig | None:
        """Alias of :meth:`get` (symmetry with AccountLoaderRegistry.find)."""
        return self.get(index)

    def all(self) -> list[AccountConfig]:
        """Return all registered accounts, sorted by index (a snapshot copy)."""
        with self._lock:
            return sorted(self._by_index.values(), key=lambda a: a.index)

    def __len__(self) -> int:
        with self._lock:
            return len(self._by_index)

    def __iter__(self):
        return iter(self.all())

    def __contains__(self, index: int) -> bool:
        with self._lock:
            return index in self._by_index


# ── AccountLoader registry ────────────────────────────────────────────────────

class AccountLoaderRegistry:
    """Thread-safe map from account index to its `AccountLoader`."""

    def __init__(self) -> None:
        self._registry: dict[int, AccountLoader] = {}
        self._lock = threading.Lock()

    def register(self, account_index: int, loader: AccountLoader) -> None:
        """Register (or replace) the loader for *account_index*."""
        with self._lock:
            self._registry[account_index] = loader

    def get(self, account_index: int) -> AccountLoader:
        """
        Return the loader for *account_index*.

        Raises:
            LoaderNotFoundError: If no loader is registered for the index.
                (Unlike AccountRegistry.get, which returns None — use
                :meth:`find` for the non-raising form.)
        """
        with self._lock:
            try:
                return self._registry[account_index]
            except KeyError:
                raise LoaderNotFoundError(account_index) from None

    def find(self, account_index: int) -> AccountLoader | None:
        """Return the loader for *account_index*, or ``None`` (never raises)."""
        with self._lock:
            return self._registry.get(account_index)

    def remove(self, account_index: int) -> AccountLoader | None:
        """Remove and return the loader for *account_index*, or ``None``."""
        with self._lock:
            return self._registry.pop(account_index, None)

    def all(self) -> dict[int, AccountLoader]:
        """Return a shallow copy of the full registry mapping."""
        with self._lock:
            return dict(self._registry)

    def __len__(self) -> int:
        with self._lock:
            return len(self._registry)

    def __contains__(self, account_index: int) -> bool:
        with self._lock:
            return account_index in self._registry


__all__ = ["AccountRegistry", "AccountLoaderRegistry"]
